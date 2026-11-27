import os

import mysql.connector
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, UploadFile, File, Form
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from uuid import uuid4


load_dotenv()

import ai_routes  # noqa: E402  (imported after load_dotenv so it sees .env values)
import ai_store  # noqa: E402

app = FastAPI(
    title="VisualRecall API",
    lifespan=ai_routes.lifespan,
    dependencies=[Depends(ai_routes.require_api_key)],
)
app.include_router(ai_routes.router)

# Set UPLOAD_DIR to a Railway Volume path so photos survive redeploys.
UPLOAD_DIR = ai_routes.UPLOAD_DIR
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app.mount(
    "/uploads",
    StaticFiles(directory=UPLOAD_DIR),
    name="uploads",
)

def get_connection():
    return mysql.connector.connect(
        host=os.environ["MYSQLHOST"],
        port=int(os.environ["MYSQLPORT"]),
        user=os.environ["MYSQLUSER"],
        password=os.environ["MYSQLPASSWORD"],
        database=os.environ["MYSQLDATABASE"],
    )


@app.get("/")
def home():
    return {"message": "FastAPI is working"}


@app.get("/db-test")
def database_test():
    connection = None
    cursor = None

    try:
        connection = mysql.connector.connect(
            host=os.environ["MYSQLHOST"],
            port=int(os.environ["MYSQLPORT"]),
            user=os.environ["MYSQLUSER"],
            password=os.environ["MYSQLPASSWORD"],
            database=os.environ["MYSQLDATABASE"],
        )

        cursor = connection.cursor()
        cursor.execute("SELECT DATABASE(), NOW()")
        database_name, current_time = cursor.fetchone()

        return {
            "message": "Database connection works",
            "database": database_name,
            "server_time": str(current_time),
        }

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Could not connect to the database",
        )

    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()

@app.get("/captures")
def get_captures():
    connection = None
    cursor = None

    try:
        connection = get_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                capture_id,
                job_id,
                technician_id,
                media_type,
                media_url,
                captured_at,
                uploaded_at,
                device_source
            FROM captures
            ORDER BY captured_at DESC
        """)

        captures = cursor.fetchall()

        return captures

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Could not retrieve captures",
        )

    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()

@app.post("/captures/upload")
async def upload_capture(
    background_tasks: BackgroundTasks,
    job_id: int = Form(...),
    technician_id: int = Form(...),
    photo: UploadFile = File(...),
    device_source: str = Form("Android"),
    captured_at: str | None = Form(None, description="when the photo was taken, ISO 8601; defaults to upload time"),
    beacon_id: str | None = Form(None, description="strongest BLE beacon ID seen by the phone"),
    beacon_rssi: int | None = Form(None),
):
    captured_at_value = ai_routes.parse_time(captured_at)

    if photo.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(
            status_code=400,
            detail="Only JPEG, PNG, and WebP images are supported",
        )

    file_extension = Path(photo.filename or "").suffix.lower()

    if file_extension not in [".jpg", ".jpeg", ".png", ".webp"]:
        file_extension = ".jpg"

    file_name = f"{uuid4()}{file_extension}"
    file_path = UPLOAD_DIR / file_name

    connection = None
    cursor = None

    try:
        photo_data = await photo.read()
        file_path.write_bytes(photo_data)

        media_url = f"/uploads/{file_name}"

        connection = get_connection()
        cursor = connection.cursor()

        cursor.execute(
            """
            INSERT INTO captures
            (
                job_id,
                technician_id,
                media_type,
                media_url,
                captured_at,
                device_source
            )
            VALUES (%s, %s, 'photo', %s, COALESCE(%s, NOW(3)), %s)
            """,
            (
                job_id,
                technician_id,
                media_url,
                captured_at_value,
                device_source,
            ),
        )

        connection.commit()
        capture_id = cursor.lastrowid

    except Exception:
        if file_path.exists():
            file_path.unlink()

        raise HTTPException(
            status_code=500,
            detail="Could not upload photo",
        )

    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()

    # Claude tags the photo in the background, so the upload response isn't slowed down.
    ai_status = ai_routes.schedule_tagging(
        background_tasks, capture_id, media_url, captured_at_value, beacon_id, beacon_rssi
    )

    return {
        "message": "Photo uploaded successfully",
        "capture_id": capture_id,
        "media_url": media_url,
        "ai_status": ai_status,
    }

@app.delete("/captures")
def clear_captures():
    connection = None
    cursor = None

    try:
        connection = get_connection()
        cursor = connection.cursor()

        cursor.execute("DELETE FROM captures")
        deleted_count = cursor.rowcount
        ai_store.clear_all(cursor)  # AI tags for those photos go too

        connection.commit()

        # Delete uploaded image files from the uploads folder
        for file_path in UPLOAD_DIR.iterdir():
            if file_path.is_file():
                file_path.unlink()

        return {
            "message": "Captures cleared successfully",
            "deleted_count": deleted_count,
        }

    except Exception:
        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Could not clear captures",
        )

    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()