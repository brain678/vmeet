# --- PATCH: Add time limit support to session creation and enforce in get-session-status ---
import time
import os
import sys
import shutil
import logging
import traceback
import random
import requests
import cv2
from fastapi import FastAPI, UploadFile, Form, HTTPException, Request, Response, Query, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.background import BackgroundTask
from dotenv import load_dotenv
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment
from pymongo import MongoClient, ASCENDING
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
from gridfs import GridFS
from database import db
from clerk_auth import get_current_user_id
from admin_auth import get_admin_session
from attendance_utils import (
    count_present_attendance,
    increment_session_attendee_count,
    present_attendance_query,
)
from face_verification import get_face_verifier
import io
import base64
from PIL import Image, UnidentifiedImageError
from routes.attendance import router as attendance_router
from routes.admin_sessions import router as admin_sessions_router
from routes.courses import router as courses_router
from routes.schedule import router as schedule_router
from scheduler import initialize_scheduler


app = FastAPI()


# Image upload safeguards shared by all image endpoints.
MAX_IMAGE_UPLOAD_BYTES = 5 * 1024 * 1024


async def read_bounded_image_upload(file: UploadFile) -> bytes:
    """Read an image upload without allowing unbounded memory consumption."""
    try:
        if not (file.content_type or "").lower().startswith("image/"):
            raise HTTPException(status_code=400, detail="File must be an image")

        chunks = []
        total = 0

        while True:
            chunk = await file.read(min(64 * 1024, MAX_IMAGE_UPLOAD_BYTES + 1 - total))
            if not chunk:
                break

            total += len(chunk)
            if total > MAX_IMAGE_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Image exceeds the 5 MB upload limit"
                )
            chunks.append(chunk)

        if total == 0:
            raise HTTPException(status_code=400, detail="Uploaded image is empty")

        image_bytes = b"".join(chunks)
        try:
            with Image.open(io.BytesIO(image_bytes)) as image:
                if image.format not in {"JPEG", "PNG", "WEBP"}:
                    raise HTTPException(
                        status_code=400,
                        detail="Only JPEG, PNG, and WebP images are supported"
                    )

                width, height = image.size
                if width <= 0 or height <= 0 or width * height > 20_000_000:
                    raise HTTPException(
                        status_code=400,
                        detail="Image dimensions exceed the 20-megapixel limit"
                    )

                image.verify()
        except HTTPException:
            raise
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid image")

        return image_bytes
    finally:
        await file.close()


def require_admin(request: Request):
    authorization = request.headers.get("Authorization", "")
    token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    admin = get_admin_session(db.admins, token)
    if not admin:
        raise HTTPException(status_code=401, detail="Admin authentication required")
    return admin


def has_embedding(val) -> bool:
    """Safe check whether an embedding-like value is present.
    Avoids evaluating NumPy arrays directly in boolean context.
    """
    try:
        if val is None:
            return False
        # If value has length, treat non-empty as present
        if hasattr(val, "__len__"):
            return len(val) > 0
        return True
    except Exception:
        return True

# --- PATCH: Enforce time limit in get-session-status ---
# (No duplicate definition; keep only one get_session_status endpoint)


import time
from fastapi import FastAPI, UploadFile, Form, HTTPException, Request, Response, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.background import BackgroundTask
from dotenv import load_dotenv
from datetime import datetime, timedelta, timezone
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment
from pymongo import MongoClient, ASCENDING
from gridfs import GridFS
from database import db
import os
import sys
import logging
import traceback
import shutil
import numpy as np
from routes.attendance import router as attendance_router
from routes.auth import router as auth_router
from routes.auto_scheduler import start_auto_scheduler
import asyncio

# Configure logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler('app.log')
    ]
)
logger = logging.getLogger(__name__)
# app is already created above, so this is redundant and should be removed.
load_dotenv()

# Clerk configuration
CLERK_SECRET_KEY = os.getenv("CLERK_SECRET_KEY")
CLERK_API_URL = "https://api.clerk.com/v1"


def get_clerk_user_profile(clerk_user_id: str) -> dict:
    """Retrieve trusted, verified account details directly from Clerk."""
    if not CLERK_SECRET_KEY:
        raise HTTPException(
            status_code=503,
            detail="Account verification service is not configured"
        )

    try:
        response = requests.get(
            f"{CLERK_API_URL}/users/{clerk_user_id}",
            headers={
                "Authorization": f"Bearer {CLERK_SECRET_KEY}",
                "Content-Type": "application/json"
            },
            timeout=10
        )

        if response.status_code == 404:
            raise HTTPException(
                status_code=401,
                detail="Clerk account could not be verified"
            )

        if response.status_code in (401, 403):
            logger.error("Clerk rejected the configured server credentials")
            raise HTTPException(
                status_code=503,
                detail="Account verification service is unavailable"
            )

        response.raise_for_status()
        clerk_user = response.json()

        primary_email_id = clerk_user.get("primary_email_address_id")
        email_addresses = clerk_user.get("email_addresses", [])

        primary_email_record = next(
            (
                item for item in email_addresses
                if item.get("id") == primary_email_id
            ),
            None
        )

        if not primary_email_record:
            raise HTTPException(
                status_code=400,
                detail="Your Clerk account needs a primary email address"
            )

        primary_email = primary_email_record.get("email_address")
        verification = primary_email_record.get("verification") or {}

        if not isinstance(primary_email, str) or not primary_email.strip():
            raise HTTPException(
                status_code=400,
                detail="Your Clerk account needs a valid primary email address"
            )

        if verification.get("status") != "verified":
            raise HTTPException(
                status_code=403,
                detail="Please verify your primary email address before continuing"
            )

        first_name = clerk_user.get("first_name") or ""
        last_name = clerk_user.get("last_name") or ""
        full_name = f"{first_name} {last_name}".strip()

        if not full_name:
            full_name = clerk_user.get("username") or "User"

        return {
            "userId": clerk_user_id,
            "email": primary_email.strip(),
            "name": full_name
        }

    except HTTPException:
        raise
    except requests.RequestException:
        logger.exception("Clerk profile lookup failed")
        raise HTTPException(
            status_code=503,
            detail="Could not verify your account with Clerk"
        )
    except (ValueError, TypeError, AttributeError):
        logger.exception("Invalid response received from Clerk")
        raise HTTPException(
            status_code=502,
            detail="Invalid account verification response"
        )

def delete_clerk_user(clerk_user_id: str) -> bool:
    """Delete a user from Clerk"""
    if not CLERK_SECRET_KEY:
        logger.warning("CLERK_SECRET_KEY not configured, skipping Clerk user deletion")
        return False

    try:
        headers = {
            "Authorization": f"Bearer {CLERK_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        response = requests.delete(
            f"{CLERK_API_URL}/users/{clerk_user_id}",
            headers=headers,
            timeout=10
        )

        if response.status_code == 204:
            logger.info(f"Successfully deleted Clerk user: {clerk_user_id}")
            return True
        elif response.status_code == 404:
            logger.warning(f"Clerk user not found: {clerk_user_id}")
            return True  # User doesn't exist, consider it successful
        else:
            logger.error(f"Error deleting Clerk user {clerk_user_id}: {response.status_code} - {response.text}")
            return False
    except Exception as e:
        logger.error(f"Exception deleting Clerk user {clerk_user_id}: {str(e)}")
        return False




# Configure CORS
# Configure CORS using explicitly permitted frontend origins
allowed_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3000,http://localhost:3001"
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



# Create uploads directory if it doesn't exist
UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Manage background scheduler tasks
@app.on_event("startup")
async def startup_event():
    """Initialize background schedulers."""
    app.state.background_tasks = []

    try:
        scheduler = initialize_scheduler()

        if scheduler:
            logger.info("Background session scheduler initialized")
        else:
            logger.warning("Session scheduler returned no instance")

        # Automatically start scheduled classes
        auto_start_task = start_auto_scheduler()
        app.state.background_tasks.append(auto_start_task)

        logger.info("All background tasks initialized")

    except Exception:
        logger.exception("Error initializing background schedulers")


@app.on_event("shutdown")
async def shutdown_event():
    """Stop background tasks and schedulers cleanly."""

    tasks = getattr(app.state, "background_tasks", [])

    for task in tasks:
        task.cancel()

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    try:
        from scheduler import SessionScheduler
        SessionScheduler().stop()
        logger.info("Session scheduler stopped")
    except Exception:
        logger.exception("Error stopping session scheduler")

@app.get("/")
async def health_check():
    try:
        # Test database connection
        if not db.ping():
            raise Exception("Database connection failed")
        return {"status": "healthy", "mongodb": "connected"}
    except Exception as e:
        logger.error(f"Health check failed: {str(e)}")
        return JSONResponse(
            status_code=500,
            content={"status": "unhealthy", "error": str(e)}
        )

@app.post("/upload-profile-image")
async def upload_profile_image(
    file: UploadFile = Form(...),
    current_user_id: str = Depends(get_current_user_id)
):
    """Store a lecturer/student profile photo without running face-verification checks."""
    logger.info(f"Received profile image upload request for user: {current_user_id}")

    try:
        if not (file.content_type or '').startswith('image/'):
            raise HTTPException(status_code=400, detail="File must be an image")

        image_bytes = await read_bounded_image_upload(file)
        with Image.open(io.BytesIO(image_bytes)) as validated_image:
            mime_type = {
                "JPEG": "image/jpeg",
                "PNG": "image/png",
                "WEBP": "image/webp"
            }[validated_image.format]
        base64_image = base64.b64encode(image_bytes).decode('utf-8')
        data_url = f"data:{mime_type};base64,{base64_image}"

        def update_user():
            return db.users.update_one(
                {"userId": current_user_id},
                {"$set": {
                    "profilePicture": data_url,
                    "lastProfilePicUpdate": datetime.utcnow(),
                    "lastUpdated": datetime.utcnow()
                }}
            )

        result = db.retry_operation(update_user)
        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="User profile not found")
        logger.info(f"Profile photo stored for user {current_user_id}: modified={result.modified_count}, upserted={result.upserted_id is not None}")

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Profile photo uploaded successfully",
                "userId": current_user_id,
                "profilePicture": data_url
            }
        )

    except HTTPException as he:
        logger.error(f"HTTP exception in upload_profile_image: {str(he)}")
        raise he
    except Exception as e:
        logger.error(f"Error in upload_profile_image: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": "An unexpected error occurred while uploading the profile photo. Please try again."
            }
        )


@app.post("/upload-face-image")
async def upload_face_image(
    name: str = Form(""),
    matric: str = Form(""),
    department: str = Form(""),
    file: UploadFile = Form(...),
    current_user_id: str = Depends(get_current_user_id)
):
    logger.info(f"Received face image upload request for user: {current_user_id}")
    face_verifier = get_face_verifier()

    try:
        # Validate required input
        if not current_user_id:
            raise HTTPException(status_code=400, detail="User ID is required")

        # Validate file type
        if not (file.content_type or '').startswith('image/'):
            raise HTTPException(status_code=400, detail="File must be an image")

        # Read uploaded image into memory (avoid disk I/O)
        image_bytes = await read_bounded_image_upload(file)

        # Verify face quality with enhanced security checks using in-memory bytes
        logger.debug("Verifying face quality and liveness (in-memory)...")
        verification_result = face_verifier.verify_face_quality_from_bytes(image_bytes)

        if not verification_result.get("valid", False):
            logger.warning(f"Face verification failed: {verification_result.get('reason')}")
            raise HTTPException(
                status_code=400,
                detail=f"Face verification failed: {verification_result.get('reason')}"
            )

        # Check confidence score
        confidence = verification_result.get("confidence", 0)
        if confidence < 0.55:  # Lowered from 0.65 due to frontend liveness verification
            logger.warning(f"Face confidence too low: {confidence}")
            raise HTTPException(
                status_code=400,
                detail=f"Face quality not sufficient. Please ensure good lighting and clear face. (Confidence: {confidence:.2%})"
            )

        logger.info(f"Face verified successfully. Confidence: {confidence:.2%}, Spoof Score: {verification_result.get('spoof_score', 0):.2%}")

        # Compute and cache embedding for the reference image to avoid reprocessing later
        try:
            import time as _time
            _start_up_emb = _time.perf_counter()
            embedding = face_verifier.get_embedding_from_image_bytes(image_bytes)
            _emb_time = (_time.perf_counter() - _start_up_emb) * 1000.0
            logger.info(f"upload_face_image: embedding extraction time: {_emb_time:.1f}ms for user {current_user_id}")
            if embedding is None:
                logger.warning("upload_face_image: embedding could not be computed for reference image")
        except Exception as e:
            logger.warning(f"upload_face_image: error computing embedding: {e}")
            embedding = None
        # Confirm the initialized Clerk user exists before storing a face image.
        existing_user = db.retry_operation(
            lambda: db.users.find_one({"userId": current_user_id})
        )
        if not existing_user:
            raise HTTPException(
                status_code=404,
                detail="User profile not found. Please initialize your account first."
            )

        # Reuse one file ID across retries to avoid duplicate GridFS uploads.
        file_id = ObjectId()
        filename = f"ref_{current_user_id}.jpg"

        def store_in_gridfs():
            stored_file = db.fs.find_one({"_id": file_id})
            if stored_file:
                return file_id

            bio = io.BytesIO(image_bytes)
            db.fs.put(
                bio,
                _id=file_id,
                filename=filename,
                userId=current_user_id,
                uploadedAt=datetime.utcnow()
            )

            if not db.fs.find_one({"_id": file_id}):
                raise RuntimeError("Failed to verify stored image")

            return file_id

        db.retry_operation(store_in_gridfs)

        # Save verification metadata only on the existing user profile.
        verified_at = datetime.utcnow()

        def update_user():
            update_doc = {
                "userId": current_user_id,
                "name": name,
                "matric": matric,
                "department": department,
                "lastUpdated": verified_at,
                "hasReferenceImage": True,
                "faceVerification": {
                    "verified": True,
                    "confidence": confidence,
                    "verifiedAt": verified_at,
                    "lightingQuality": verification_result.get("lighting_quality", 0),
                    "spoofScore": verification_result.get("spoof_score", 0)
                }
            }
            update_operations = {"$set": update_doc}
            if embedding is not None:
                update_doc["faceEmbedding"] = embedding
            else:
                # Never retain an embedding belonging to the previous image.
                update_operations["$unset"] = {"faceEmbedding": ""}

            return db.users.update_one(
                {"userId": current_user_id},
                update_operations,
                upsert=False
            )

        try:
            result = db.retry_operation(update_user)
        except Exception:
            # A connection failure may happen after MongoDB commits the update.
            # Confirm the exact timestamp before deciding whether to delete
            # the newly uploaded GridFS file.
            try:
                saved_user = db.users.find_one(
                    {
                        "userId": current_user_id,
                        "faceVerification.verifiedAt": verified_at
                    },
                    {"_id": 1}
                )
                if saved_user:
                    logger.warning(
                        "upload_face_image: metadata update was committed "
                        "despite an operation error; preserving GridFS file"
                    )
                else:
                    db.fs.delete(file_id)
            except Exception:
                logger.exception(
                    "upload_face_image: unable to confirm metadata update; "
                    "preserving GridFS file to avoid breaking face verification"
                )
            raise

        if result.matched_count != 1:
            db.fs.delete(file_id)
            raise HTTPException(
                status_code=404,
                detail="User profile was not found while saving face verification."
            )

        # Keep the previous reference image until the new image and user
        # metadata have both been saved successfully.
        try:
            for old in db.fs.find({"filename": filename}):
                if old._id != file_id:
                    db.fs.delete(old._id)
        except Exception:
            # The new image and its metadata are already saved.
            # Cleanup failure must not report the upload itself as failed.
            logger.exception(
                "upload_face_image: failed to remove an older reference image "
                "for user %s; the new upload was saved",
                current_user_id
            )

        logger.info(
            f"MongoDB update result - Matched: {result.matched_count}, "
            f"Modified: {result.modified_count}"
        )

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Face image verified and uploaded successfully",
                "userId": current_user_id,
                "name": name,
                "verification": {
                    "confidence": confidence,
                    "lightingQuality": verification_result.get("lighting_quality", 0),
                    "spoofDetection": "Passed" if verification_result.get("spoof_score", 0) < 0.5 else "Warning"
                }
            }
        )

    except HTTPException as he:
        logger.error(f"HTTP Exception in upload_face_image: {str(he)}")
        raise he
    except Exception as e:
        logger.error(f"Error in upload_face_image: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": "An unexpected error occurred while processing the face image. Please try again."
            }
        )
    finally:
        # Nothing to clean up — we used in-memory buffers
        pass

@app.post("/verify-face")
async def verify_face(
    file: UploadFile = Form(...),
    current_user_id: str = Depends(get_current_user_id)
):
    userId = current_user_id
    ref_path = None
    temp_file = None

    try:
        # Read uploaded verification image into memory (avoid disk I/O)
        image_bytes = await read_bounded_image_upload(file)

        # Process verification image using FaceVerifier (in-memory)
        try:
            fv = get_face_verifier()
            logger.debug("verify_face: processing verification image in-memory")
            import time as _time
            _start = _time.perf_counter()
            verify_encoding = fv.get_embedding_from_image_bytes(image_bytes)
            _embed_time = (_time.perf_counter() - _start) * 1000.0
            logger.info(f"verify_face: embedding extraction time: {_embed_time:.1f}ms for user {userId}")
            if verify_encoding is None:
                logger.warning("verify_face: no embedding for verification image")
                raise HTTPException(status_code=400, detail={"status": "error", "reason": "no_face_detected", "message": "No face detected in the verification image"})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"verify_face: exception during processing verification image: {e}")
            raise HTTPException(status_code=400, detail={"status": "error", "reason": "processing_error", "message": str(e)})

        # Prefer cached embedding from user document to avoid reprocessing reference image
        def get_user_info():
            return db.users.find_one({"userId": userId})

        user_info = db.retry_operation(get_user_info)
        if not user_info:
            raise HTTPException(status_code=404, detail="User information not found")
        if user_info.get("role") != "student":
            raise HTTPException(status_code=403, detail="Only student accounts can mark attendance")
        ref_encoding = None
        if has_embedding(user_info.get("faceEmbedding")):
            logger.debug("verify_face: using cached faceEmbedding from user document")
            ref_encoding = user_info.get("faceEmbedding")
        else:
            # Fallback: retrieve reference image from GridFS and compute embedding
            def get_reference_image():
                ref_file = db.fs.find_one({"filename": f"ref_{userId}.jpg"})
                if not ref_file:
                    raise HTTPException(status_code=404, detail="No reference image found. Please register first.")
                return ref_file

            ref_file = db.retry_operation(get_reference_image)
            # Retrieve reference image bytes from GridFS and compute embedding in-memory
            try:
                ref_bytes = db.fs.get(ref_file._id).read()
                fv = get_face_verifier()
                import time as _time
                _start_ref = _time.perf_counter()
                ref_encoding = fv.get_embedding_from_image_bytes(ref_bytes)
                _ref_time = (_time.perf_counter() - _start_ref) * 1000.0
                logger.info(f"verify_face: reference embedding extraction time: {_ref_time:.1f}ms for user {userId}")
                if ref_encoding is None:
                    logger.warning("verify_face: no embedding for reference image (GridFS)")
                    raise HTTPException(status_code=500, detail={"status": "error", "reason": "reference_embedding_missing", "message": "Error processing reference image: embedding not found"})
                # Store computed reference embedding back to user document for caching (migration)
                try:
                    db.users.update_one({"userId": userId}, {"$set": {"faceEmbedding": ref_encoding}})
                    logger.info(f"verify_face: cached reference embedding for user {userId}")
                except Exception as _e:
                    logger.warning(f"verify_face: failed to cache reference embedding for user {userId}: {_e}")
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"verify_face: exception during processing reference image: {e}")
                raise HTTPException(status_code=500, detail={"status": "error", "reason": "reference_processing_error", "message": str(e)})

        # Verify face match using embeddings (cosine similarity)
        cosine_threshold = float(os.getenv('FACE_COSINE_THRESHOLD', '0.4'))
        import time as _time
        _start_cmp = _time.perf_counter()
        comparison = fv.compare_embeddings(ref_encoding, verify_encoding, cosine_threshold=cosine_threshold)
        _cmp_time = (_time.perf_counter() - _start_cmp) * 1000.0
        face_distance = comparison.get("distance", 1.0)
        logger.info(f"verify_face: comparison time: {_cmp_time:.1f}ms for user {userId}")

        if not comparison.get("match"):
            return JSONResponse(
                status_code=401,
                content={"status": "error", "reason": "identity_mismatch", "message": "Face verification failed. Identity does not match reference."}
            )

        logger.info(
            f"Face verification successful for user {userId}; attendance not yet recorded"
        )
        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Face verified successfully",
                "face_distance": float(face_distance)
            }
        )

    except HTTPException as he:
        logger.error(f"HTTP Exception in verify_face: {str(he)}")
        raise he
    except Exception as e:
        logger.error(f"Error in verify_face: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={"detail": f"An error occurred: {str(e)}"}
        )
    finally:
        # Clean up temporary files
        for temp_path in [temp_file, ref_path]:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception as e:
                    logger.error(f"Error removing temporary file {temp_path}: {str(e)}")

@app.post("/create-attendance-session")
async def create_attendance_session(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        session_id = data.get("sessionId")
        host_id = current_user_id
        class_title = data.get("classTitle")

        # Input validation
        if not session_id:
            return JSONResponse(
                status_code=400,
                content={"detail": "Missing required field: sessionId"}
            )

        # Get host info with retry
        def get_host():
            return db.users.find_one({"userId": host_id})

        host = db.retry_operation(get_host)
        if not host or host.get("role") != "lecturer":
            return JSONResponse(
                status_code=403,
                content={"detail": "Only lecturers can create attendance sessions"}
            )

        # Check for existing active session with retry
        def check_existing_session():
            return db.sessions.find_one({
                "sessionId": session_id,
                "status": "active"
            })

        existing_session = db.retry_operation(check_existing_session)
        if existing_session:
            return JSONResponse(
                status_code=400,
                content={"detail": "An active session already exists with this ID"}
            )

        # Create new session with proper timezone handling and class title
        nigeria_time = datetime.utcnow().replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=1)))

        session = {
            "sessionId": session_id,
            "hostId": host_id,
            "hostName": host.get("name", "Unknown"),  # Use the lecturer's name from their profile
            "classTitle": class_title,
            "status": "active",
            "isActive": True,
            "startTime": nigeria_time.isoformat(),
            "attendeeCount": 0,
            "created_at": nigeria_time.isoformat(),
            "createdAt": nigeria_time.isoformat()  # Include both formats for compatibility
        }

        logger.info(f"Creating new session: {session}")

        # Insert session with retry
        def create_session():
            result = db.sessions.insert_one(session)
            if not result.inserted_id:
                raise Exception("Failed to create attendance session")
            return result

        result = db.retry_operation(create_session)

        logger.info(f"Created attendance session: {session_id}")
        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "sessionId": session_id,
                "classTitle": class_title,
                "message": "Attendance session created successfully"
            }
        )

    except Exception as e:
        logger.error(f"Error creating attendance session: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Failed to create attendance session: {str(e)}"
            }
        )

@app.get("/download-attendance/{session_id}")
async def download_attendance(session_id: str, current_user_id: str = Depends(get_current_user_id)):
    temp_file = None
    try:
        logger.info(f"Fetching attendance records for session: {session_id}")
          # Validate session exists with retry
        def get_session():
            return db.sessions.find_one({"sessionId": session_id})

        session = db.retry_operation(get_session)
        if not session:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "message": "Session not found"
                }
            )

        if session.get("hostId") != current_user_id:
            return JSONResponse(
                status_code=403,
                content={"detail": "You are not authorized to download this attendance report"}
            )        # Get all records with retry mechanism
        def get_records():
            return list(db.attendance.find(
                {"sessionId": session_id},
                {"_id": 0}
            ).sort("created_at", 1))

        records = db.retry_operation(get_records)
        present_count = count_present_attendance(db, session_id)

        logger.info(f"Found {len(records)} attendance records")

        if not records:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "No attendance records available for download",
                    "records": []
                }
            )

        # Create new workbook with enhanced styling
        wb = Workbook()
        ws = wb.active
        ws.title = "Attendance"

        # Add detailed session information
        ws.merge_cells('A1:E1')
        ws['A1'] = f"Attendance Records for Session: {session_id}"
        ws['A1'].font = Font(bold=True, size=14)
        ws['A1'].alignment = Alignment(horizontal='center')

        # Add session metadata
        ws['A2'] = f"Host: {session.get('hostName', 'Unknown')}"
        ws['A3'] = f"Start Time: {session.get('startTime', 'N/A')}"
        ws['A4'] = f"End Time: {session.get('endTime', 'N/A')}"
        ws['A5'] = f"Total Present: {present_count}"
        ws['A6'] = f"Generated at: {datetime.now(timezone(timedelta(hours=1))).strftime('%Y-%m-%d %H:%M:%S %Z')}"

        # Start data from row 8
        headers = ["Name", "Matric Number", "Department", "Time", "Status", "Verification Score"]
        for col, header in enumerate(headers, start=1):
            cell = ws.cell(row=8, column=col)
            cell.value = header
            cell.font = Font(bold=True)
            cell.alignment = Alignment(horizontal='center')
            ws.column_dimensions[cell.column_letter].width = max(15, len(header) + 2)

        # Add records with enhanced formatting
        for row, record in enumerate(records, start=9):
            # Basic info
            ws.cell(row=row, column=1).value = record.get("name", "")
            ws.cell(row=row, column=2).value = record.get("matric", "")
            ws.cell(row=row, column=3).value = record.get("department", "")

            # Format timestamp
            try:
                if not record.get("timestamp"):
                    raise ValueError("No attendance timestamp")
                timestamp = datetime.fromisoformat(record.get("timestamp", ""))
                if not timestamp.tzinfo:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                nigeria_time = timestamp.astimezone(timezone(timedelta(hours=1)))
                formatted_time = nigeria_time.strftime("%Y-%m-%d %I:%M %p")
                ws.cell(row=row, column=4).value = formatted_time
            except Exception as e:
                logger.error(f"Error formatting timestamp: {e}")
                ws.cell(row=row, column=4).value = record.get("timestamp", "Time not available")

            # Status and verification info
            attendance_status = record.get("attendanceStatus", "present")
            ws.cell(row=row, column=5).value = attendance_status.title()
            face_distance = record.get("face_distance")
            if attendance_status == "present" and face_distance is not None:
                confidence = round((1 - float(face_distance)) * 100, 2)
                ws.cell(row=row, column=6).value = f"{confidence}%"

            # Adjust column widths
            for col in range(1, 7):
                cell = ws.cell(row=row, column=col)
                current_width = ws.column_dimensions[cell.column_letter].width
                content_length = len(str(cell.value))
                if content_length + 2 > current_width:
                    ws.column_dimensions[cell.column_letter].width = content_length + 2

        # Create a properly formatted filename
        formatted_date = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"attendance_{session_id}_{formatted_date}.xlsx"
        temp_file = os.path.join(UPLOAD_DIR, filename)

        # Save with error handling
        try:
            wb.save(temp_file)
        except Exception as e:
            logger.error(f"Error saving Excel file: {e}")
            raise Exception("Failed to generate Excel file")

        return FileResponse(
            temp_file,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=filename,
            background=BackgroundTask(os.remove, temp_file)
        )

    except Exception as e:
        logger.error(f"Error generating attendance report: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error generating attendance report: {str(e)}"
            }
        )
@app.get("/attendance/{session_id}")
async def get_attendance(session_id: str, current_user_id: str = Depends(get_current_user_id)):
    try:
        session = db.sessions.find_one({"sessionId": session_id})
        if not session:
            return JSONResponse(status_code=404, content={"detail": "Session not found"})
        if session.get("hostId") != current_user_id:
            return JSONResponse(status_code=403, content={"detail": "You are not authorized to view these attendance records"})

        logger.info(f"Fetching attendance records for session: {session_id}")
        # Get all records for this session ordered by timestamp
        records = list(db.attendance.find(
            {"sessionId": session_id},
            {"_id": 0}  # Exclude MongoDB ID
        ).sort("created_at", 1))  # Sort by creation time

        logger.info(f"Found {len(records)} attendance records")

        if not records:
            logger.info(f"No records yet for session {session_id}")
            return {
                "status": "success",
                "data": {
                    "session_id": session_id,
                    "total_records": 0,
                    "records": []
                }
            }

        # Format the timestamps for frontend display
        for record in records:
            try:
                timestamp = datetime.fromisoformat(record["timestamp"])
                # Make sure timestamp has timezone info
                if not timestamp.tzinfo:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                # Convert to Nigeria timezone
                nigeria_time = timestamp.astimezone(timezone(timedelta(hours=1)))
                record["formattedTime"] = nigeria_time.strftime("%Y-%m-%d %H:%M:%S")
            except Exception as e:
                logger.error(f"Error formatting timestamp for record: {e}")
                record["formattedTime"] = record["timestamp"]

        return {
            "status": "success",
            "data": {
                "session_id": session_id,
                "total_records": len(records),
                "records": records
            }
        }

    except Exception as e:
        logger.error(f"Error retrieving attendance records: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error retrieving attendance records: {str(e)}"
            }
        )

@app.get("/admin/users/{user_id}")
async def get_admin_user_details(user_id: str, request: Request):
    require_admin(request)
    try:
        user = db.retry_operation(lambda: db.users.find_one({"userId": user_id}))
        if not user:
            return JSONResponse(
                status_code=404,
                content={"status": "error", "detail": "User not found"}
            )

        registered_at = user.get("registeredAt")
        last_updated = user.get("lastUpdated")
        last_courses_update = user.get("lastCoursesUpdate")

        has_face_image = db.fs.exists({"filename": f"ref_{user_id}.jpg"})
        courses_data = []

        for course_id in user.get("courses", []):
            course_filter = (
                {"_id": ObjectId(course_id)}
                if isinstance(course_id, str) and len(course_id) == 24
                else {"_id": course_id}
            )
            course = db.courses.find_one(course_filter)
            if course:
                courses_data.append({
                    "_id": str(course.get("_id", "")),
                    "code": course.get("code", ""),
                    "title": course.get("title", "")
                })

        role_data = {}
        if user.get("role") == "student":
            attendance_records = db.get_student_attendance(user_id)
            is_registered = user.get("isRegistered", False)
            role_data = {
                "attendanceCount": sum(
                    1 for record in attendance_records
                    if record.get("attendanceStatus", "present") == "present"
                ),
                "matricNumber": user.get("matricNumber", "") or user.get("matric", ""),
                "department": user.get("department", ""),
                "level": user.get("level", ""),
                "isRegistered": is_registered,
                "registrationComplete": is_registered and has_face_image,
                "hasReferenceImage": has_face_image
            }
        elif user.get("role") == "lecturer":
            active_sessions = db.get_lecturer_sessions(user_id, include_inactive=False)
            all_sessions = db.get_lecturer_sessions(user_id, include_inactive=True)
            role_data = {
                "activeSessions": len(active_sessions),
                "totalSessions": len(all_sessions),
                "department": user.get("department", ""),
                "isRegistered": True
            }

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "role": user.get("role"),
                "name": user.get("name", ""),
                "email": user.get("email", ""),
                "matricNumber": user.get("matricNumber", ""),
                "department": user.get("department", ""),
                "level": user.get("level", ""),
                "courses": courses_data,
                "registeredAt": registered_at.isoformat() if registered_at else None,
                "lastUpdated": last_updated.isoformat() if last_updated else None,
                "lastProfilePicUpdate": last_updated.isoformat() if last_updated else None,
                "profilePicture": user.get("profilePicture") or user.get("imageUrl") or "",
                "lastCoursesUpdate": last_courses_update.isoformat() if last_courses_update else None,
                "roleData": role_data,
                "isRegistered": user.get("isRegistered", False),
                "_id": str(user.get("_id", "")),
                "userId": user.get("userId", ""),
                "isRestricted": user.get("isRestricted", False),
                "onboardingCompleted": user.get("onboardingCompleted", True)
            }
        )
    except Exception as e:
        logger.error(f"Error retrieving admin user details: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={"status": "error", "detail": "Error retrieving user details"}
        )


@app.get("/get-user-role")
async def get_user_role(current_user_id: str = Depends(get_current_user_id)):
    userId = current_user_id
    try:
        def get_user():
            return db.users.find_one({"userId": userId})

        user = db.retry_operation(get_user)
        if not user:
            return JSONResponse(
                status_code=404,
                content={"status": "error", "detail": "User not found"}
            )

        # Convert datetime objects to ISO format strings
        registered_at = user.get("registeredAt")
        last_updated = user.get("lastUpdated")
        last_courses_update = user.get("lastCoursesUpdate")
        registered_at_str = registered_at.isoformat() if registered_at else None
        last_updated_str = last_updated.isoformat() if last_updated else None
        last_courses_update_str = last_courses_update.isoformat() if last_courses_update else None

        has_face_image = db.fs.exists({"filename": f"ref_{userId}.jpg"})
        profile_picture = user.get("profilePicture") or user.get("imageUrl") or ""
        role_data = {}

        # Get full course details if user has courses
        courses_data = []
        user_courses = user.get("courses", [])
        if user_courses:
            for course_id in user_courses:
                course = db.courses.find_one({"_id": ObjectId(course_id) if isinstance(course_id, str) and len(course_id) == 24 else course_id})
                if course:
                    courses_data.append({
                        "_id": str(course.get("_id", "")),
                        "code": course.get("code", ""),
                        "title": course.get("title", "")
                    })

        if user.get("role") == "student":
            attendance_records = db.get_student_attendance(userId)
            is_registered = user.get("isRegistered", False)
            registration_complete = is_registered and has_face_image

            role_data = {
                "attendanceCount": sum(1 for record in attendance_records if record.get("attendanceStatus", "present") == "present"),
                "matricNumber": user.get("matricNumber", "") or user.get("matric", ""),
                "department": user.get("department", ""),
                "level": user.get("level", ""),
                "isRegistered": is_registered,
                "registrationComplete": registration_complete,
                "hasReferenceImage": has_face_image
            }
        elif user.get("role") == "lecturer":
            active_sessions = db.get_lecturer_sessions(userId, include_inactive=False)
            all_sessions = db.get_lecturer_sessions(userId, include_inactive=True)
            role_data = {
                "activeSessions": len(active_sessions),
                "totalSessions": len(all_sessions),
                "department": user.get("department", ""),
                "isRegistered": True
            }

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "role": user.get("role"),
                "name": user.get("name", ""),
                "email": user.get("email", ""),
                "matricNumber": user.get("matricNumber", ""),
                "department": user.get("department", ""),
                "level": user.get("level", ""),
                "courses": courses_data,
                "registeredAt": registered_at_str,
                "lastUpdated": last_updated_str,
                "lastProfilePicUpdate": last_updated_str,
                "profilePicture": profile_picture,
                "lastCoursesUpdate": last_courses_update_str,
                "roleData": role_data,
                "isRegistered": user.get("isRegistered", False),
                "_id": str(user.get("_id", "")),
                "userId": user.get("userId", ""),
                "isRestricted": user.get("isRestricted", False),
                "onboardingCompleted": user.get("onboardingCompleted", True)
            }
        )

    except Exception as e:
        logger.error(f"Error getting user role: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error retrieving user role: {str(e)}"
            }
        )


@app.get("/onboarding-status")
async def get_onboarding_status(current_user_id: str = Depends(get_current_user_id)):
    """Return whether a user should see first-time onboarding."""
    try:
        userId = current_user_id

        def get_user():
            return db.users.find_one({"userId": userId})

        user = db.retry_operation(get_user)
        if not user:
            return JSONResponse(
                status_code=404,
                content={"status": "error", "detail": "User not found"}
            )

        onboarding_completed = user.get("onboardingCompleted", True)

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "needsOnboarding": onboarding_completed is False,
                "onboardingCompleted": onboarding_completed,
            },
        )
    except Exception as e:
        logger.error(f"Error fetching onboarding status: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error fetching onboarding status: {str(e)}",
            },
        )


@app.post("/complete-onboarding")
async def complete_onboarding(current_user_id: str = Depends(get_current_user_id)):
    """Mark first-time onboarding as completed for a user."""
    try:
        def mark_complete():
            return db.users.update_one(
                {"userId": current_user_id},
                {
                    "$set": {
                        "onboardingCompleted": True,
                        "onboardingCompletedAt": datetime.utcnow(),
                        "lastUpdated": datetime.utcnow(),
                    }
                },
            )

        result = db.retry_operation(mark_complete)
        if result.matched_count == 0:
            return JSONResponse(
                status_code=404,
                content={"status": "error", "detail": "User not found"}
            )

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Onboarding completed",
                "onboardingCompleted": True,
            },
        )
    except Exception as e:
        logger.error(f"Error completing onboarding: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error completing onboarding: {str(e)}",
            },
        )

@app.get("/get-lecturer-courses")
async def get_lecturer_courses(
    current_user_id: str = Depends(get_current_user_id)
):
    """Get course details for the authenticated lecturer."""
    try:
        user = db.retry_operation(
            lambda: db.users.find_one({"userId": current_user_id})
        )

        if not user:
            raise HTTPException(status_code=404, detail="Lecturer not found")

        if user.get("role") != "lecturer":
            raise HTTPException(status_code=403, detail="User is not a lecturer")

        courses_list = []

        for course_id in user.get("courses", []):
            try:
                obj_id = ObjectId(course_id) if isinstance(course_id, str) else course_id
                course = db.courses.find_one({"_id": obj_id})
                if course:
                    courses_list.append({
                        "code": course.get("code", ""),
                        "title": course.get("title", ""),
                        "id": str(course.get("_id", ""))
                    })
            except Exception:
                logger.exception("Error fetching lecturer course")

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "courses": courses_list,
                "count": len(courses_list)
            }
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error retrieving lecturer courses")
        raise HTTPException(
            status_code=500,
            detail="Error retrieving lecturer courses"
        )

@app.post("/set-user-role")
async def set_user_role(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        role = data.get("role")
        courses = data.get("courses", [])

        if role not in ["lecturer", "student"]:
            return JSONResponse(
                status_code=400,
                content={"status": "error", "detail": "Invalid role"}
            )

        if not isinstance(courses, list):
            return JSONResponse(
                status_code=400,
                content={"status": "error", "detail": "Courses must be a list"}
            )

        # Always verify the authenticated identity directly with Clerk.
        clerk_profile = get_clerk_user_profile(current_user_id)

        if role == "student":
            email = clerk_profile["email"]
            name = clerk_profile["name"]
        else:
            # Lecturer email may be an institutional contact address.
            email = data.get("email")
            name = data.get("name")

            if (
                not isinstance(email, str) or not email.strip()
                or not isinstance(name, str) or not name.strip()
            ):
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "detail": "A valid lecturer name and email are required"
                    }
                )

            email = email.strip()
            name = name.strip()

        existing_user = db.get_user_by_id(current_user_id)

        if existing_user and existing_user.get("role") != role:
            if existing_user.get("isRegistered"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "detail": "Cannot change role of registered user"
                    }
                )

        update_doc = {
            "userId": current_user_id,
            "email": email,
            "name": name,
            "role": role,
            "lastUpdated": datetime.utcnow()
        }

        if role == "lecturer":
            update_doc["department"] = data.get("department")
            update_doc["courses"] = courses
            update_doc["lastCoursesUpdate"] = datetime.utcnow()
            update_doc["isRegistered"] = True

        if not existing_user:
            update_doc["registeredAt"] = datetime.utcnow()
            update_doc["onboardingCompleted"] = False

        result = db.retry_operation(
            lambda: db.users.update_one(
                {"userId": current_user_id},
                {"$set": update_doc},
                upsert=True
            )
        )

        if result.matched_count > 0 or result.upserted_id:
            updated_user = db.get_user_by_id(current_user_id)
            if not updated_user:
                raise RuntimeError("Updated user could not be retrieved")

            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "User role updated successfully",
                    "user": {
                        "userId": current_user_id,
                        "role": role,
                        "name": name,
                        "email": email,
                        "department": updated_user.get("department"),
                        "courses": updated_user.get("courses", []),
                        "registeredAt": (
                            updated_user["registeredAt"].isoformat()
                            if updated_user.get("registeredAt") else None
                        ),
                        "lastUpdated": (
                            updated_user["lastUpdated"].isoformat()
                            if updated_user.get("lastUpdated") else None
                        ),
                        "lastCoursesUpdate": (
                            updated_user["lastCoursesUpdate"].isoformat()
                            if updated_user.get("lastCoursesUpdate") else None
                        )
                    }
                }
            )

        return JSONResponse(
            status_code=500,
            content={"status": "error", "detail": "Failed to update user role"}
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error setting user role")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "detail": "Error setting user role"}
        )

@app.post("/initialize-user-from-google")
async def initialize_user_from_google(
    current_user_id: str = Depends(get_current_user_id)
):
    """Initialize a MongoDB profile using verified Clerk account details."""
    try:
        profile = get_clerk_user_profile(current_user_id)
        now = datetime.utcnow()

        initial_user_doc = {
            **profile,
            "createdAt": now,
            "registeredAt": now,
            "lastUpdated": now,
            "signupMethod": "clerk",
            "status": "active",
            "isRegistered": False,
            "registrationSource": "clerk-auth",
            "onboardingCompleted": False,
        }

        result = db.retry_operation(
            lambda: db.users.update_one(
                {"userId": current_user_id},
                {"$setOnInsert": initial_user_doc},
                upsert=True
            )
        )

        existing_user = db.get_user_by_id(current_user_id)
        if not existing_user:
            raise RuntimeError("User initialization could not be confirmed")

        was_created = result.upserted_id is not None

        return JSONResponse(
            status_code=201 if was_created else 200,
            content={
                "status": "success",
                "message": (
                    "User initialized successfully"
                    if was_created else "User already initialized"
                ),
                "user": {
                    "userId": current_user_id,
                    "email": existing_user.get("email"),
                    "name": existing_user.get("name"),
                    "role": existing_user.get("role"),
                    "signupMethod": existing_user.get("signupMethod", "clerk")
                }
            }
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error initializing Clerk user")
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": "Error initializing user account"
            }
        )

@app.post("/end-attendance-session")
async def end_attendance_session(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        session_id = data.get("sessionId")
        if not session_id:
            return JSONResponse(
                status_code=400,
                content={"detail": "Missing required field: sessionId"}
            )

        session = db.retry_operation(
            lambda: db.sessions.find_one({"sessionId": session_id})
        )
        if not session:
            return JSONResponse(status_code=404, content={"detail": "Session not found"})

        if session.get("hostId") != current_user_id:
            raise HTTPException(
                status_code=403,
                detail="You are not authorized to end this session"
            )

        nigeria_time = datetime.now(timezone.utc).astimezone(
            timezone(timedelta(hours=1))
        )
        end_time = nigeria_time.isoformat()
        completion_token = str(uuid4())

        # Retry-safe: this request can recognize its own successful transition.
        result = db.retry_operation(lambda: db.sessions.update_one(
            {
                "sessionId": session_id,
                "hostId": current_user_id,
                "status": "active",
            },
            {
                "$set": {
                    "status": "completed",
                    "completionRequestToken": completion_token,
                    "isActive": False,
                    "endTime": end_time,
                    "absenceFinalizationStatus": "pending",
                    "absenceFinalizationQueuedAt": nigeria_time,
                    "downloadUrl": f"/download-attendance/{session_id}",
                    "lastUpdated": datetime.now(timezone.utc).replace(tzinfo=None),
                }
            }
        ))

        if result.modified_count != 1:
            # A concurrent request or scheduler may have completed it already.
            latest = db.retry_operation(
                lambda: db.sessions.find_one({"sessionId": session_id})
            )
            if not latest or latest.get("status") != "completed":
                return JSONResponse(
                    status_code=409,
                    content={"detail": "Session is no longer active"}
                )
            if latest.get("completionRequestToken") != completion_token:
                return JSONResponse(
                    status_code=409,
                    content={"detail": "Session was completed by another request"}
                )
            end_time = latest.get("endTime") or end_time

        record_count = db.retry_operation(
            lambda: db.attendance.count_documents({"sessionId": session_id})
        )

        logger.info(
            "Attendance session %s completed; absence finalization queued",
            session_id,
        )
        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Attendance session ended successfully",
                "downloadUrl": f"/download-attendance/{session_id}",
                "recordCount": record_count,
                "absenceFinalizationStatus": "pending",
                "sessionEndTime": end_time,
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error ending attendance session: %s", str(e))
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": "Error ending attendance session"
            }
        )

@app.get("/get-attendance-records")
async def get_attendance_records(
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        logger.info(f"Fetching attendance records for user: {current_user_id}")
        user = db.users.find_one({"userId": current_user_id})
        if not user:
            return JSONResponse(status_code=404, content={"detail": "User not found"})

        if user.get("role") == "lecturer":
            # Include classTitle in the projection
            sessions = list(db.sessions.find(
                {"hostId": current_user_id},
                {
                    "_id": 0,
                    "sessionId": 1,
                    "classTitle": 1,  # Include classTitle
                    "status": 1,
                    "startTime": 1,
                    "endTime": 1,
                    "hostName": 1,
                    "isActive": 1,
                    "attendeeCount": 1
                }
            ).sort("created_at", -1))

            for session in sessions:
                session["attendeeCount"] = count_present_attendance(db, session["sessionId"])
                # Format timestamps if they exist
                if "startTime" in session:
                    try:
                        start_time = datetime.fromisoformat(session["startTime"])
                        nigeria_start_time = start_time.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=1)))
                        session["startTime"] = nigeria_start_time.isoformat()
                    except Exception as e:
                        logger.error(f"Error formatting startTime: {e}")
                if "endTime" in session:
                    try:
                        end_time = datetime.fromisoformat(session["endTime"])
                        nigeria_end_time = end_time.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=1)))
                        session["endTime"] = nigeria_end_time.isoformat()
                    except Exception as e:
                        logger.error(f"Error formatting endTime: {e}")
            return sessions
        else:
            records = list(db.attendance.find({"userId": current_user_id}, {"_id": 0}).sort("created_at", -1))
            for record in records:
                session = db.sessions.find_one({"sessionId": record["sessionId"]})
                if session:
                    record["hostName"] = session.get("hostName", "Unknown")
                    record["status"] = session.get("status", "completed")
                record.setdefault("attendanceStatus", "present")
            return records

    except Exception as e:
        logger.error(f"Error fetching attendance records: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(status_code=500, content={"detail": f"Error fetching attendance records: {str(e)}"})

@app.post("/register-student")
async def register_student(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        user_id = current_user_id
        matric_number = data.get("matricNumber")
        department = data.get("department")
        level = data.get("level")
        name = data.get("name")
        courses = data.get("courses", [])  # Get courses array from request

        # Enhanced input validation
        if not all([user_id, matric_number, department, level, name]):
            missing_fields = [field for field, value in {
                "userId": user_id,
                "matricNumber": matric_number,
                "department": department,
                "level": level,
                "name": name
            }.items() if not value]
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": f"Missing required fields: {', '.join(missing_fields)}"
                }
            )

        # Check if this is an update operation
        is_update = data.get("isUpdate", False)

        def get_existing_user():
            return db.users.find_one({"userId": user_id})

        existing_user = db.retry_operation(get_existing_user)

        # Only an account that has completed role selection as a student
        # may register or update student information.
        if not existing_user or existing_user.get("role") != "student":
            raise HTTPException(
                status_code=403,
                detail="Select the student role before completing registration"
            )

        # Profile updates are only allowed after initial registration.
        if is_update and not existing_user.get("isRegistered"):
            raise HTTPException(
                status_code=400,
                detail="You must complete registration before updating your profile"
            )

        # Prevent duplicate initial registration.
        if not is_update and existing_user.get("isRegistered"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "detail": "User is already registered",
                        "user": {
                            "matricNumber": existing_user.get("matricNumber"),
                            "department": existing_user.get("department"),
                            "level": existing_user.get("level"),
                            "name": existing_user.get("name")
                        }
                    }
                )

        # Prepare update document with enhanced metadata
        update_doc = {
            "userId": user_id,
            "lastUpdated": datetime.utcnow(),
            "updatedBy": user_id,
            "updateSource": "web"
        }
        # Common fields for both update and registration
        update_doc.update({
            "lastUpdated": datetime.utcnow()
        })

        if is_update:
            # Only allow updating specific fields during update
            if level:
                update_doc["level"] = level
            if department:
                update_doc["department"] = department
            if name:
                update_doc["name"] = name
            if matric_number:
                update_doc["matricNumber"] = matric_number
            if courses:
                update_doc["courses"] = courses
                # Update the lastCoursesUpdate timestamp when courses change
                update_doc["lastCoursesUpdate"] = datetime.utcnow()
        else:
            # For new registrations, include all fields
            update_doc.update({
                "matricNumber": matric_number,
                "department": department,
                "name": name,
                "level": level,
                "courses": courses,  # Save courses for new registrations
                "role": "student",
                "isRegistered": True,
                "registeredAt": datetime.utcnow(),
                "lastCoursesUpdate": datetime.utcnow(),  # Set lastCoursesUpdate for new registration
                "registrationSource": "web",
                "status": "active"
            })

        def update_user():
            return db.users.update_one(
                {"userId": user_id},
                {"$set": update_doc},
                upsert=False
            )

        result = db.retry_operation(update_user)

        if result.matched_count > 0:
            # Get updated user data
            updated_user = db.users.find_one({"userId": user_id})

            # Convert datetime objects to ISO format
            registered_at = updated_user.get("registeredAt")
            last_updated = updated_user.get("lastUpdated")

            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "Student registration completed successfully",
                    "user": {
                        "userId": updated_user.get("userId"),
                        "name": updated_user.get("name"),
                        "matricNumber": updated_user.get("matricNumber"),
                        "department": updated_user.get("department"),
                        "level": updated_user.get("level"),
                        "courses": updated_user.get("courses", []),
                        "registeredAt": registered_at.isoformat() if registered_at else None,
                        "lastUpdated": last_updated.isoformat() if last_updated else None
                    }
                }
            )
        else:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "detail": "Failed to update user record"
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in register_student: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": "Registration failed. Please try again."
            }
        )

@app.post("/update-lecturer-profile")
async def update_lecturer_profile(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        user_id = current_user_id
        name = data.get("name")
        email = data.get("email")
        department = data.get("department")

        if not user_id:
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": "userId is required"
                }
            )

        # Get existing user
        def get_user():
            return db.users.find_one({"userId": user_id})

        existing_user = db.retry_operation(get_user)

        if not existing_user:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "detail": "User not found"
                }
            )

        if existing_user.get("role") != "lecturer":
            return JSONResponse(
                status_code=403,
                content={
                    "status": "error",
                    "detail": "Only lecturers can use this endpoint"
                }
            )

        # Prepare update document
        update_doc = {
            "lastUpdated": datetime.utcnow()
        }

        if name:
            update_doc["name"] = name
        if email:
            update_doc["email"] = email
        if department:
            update_doc["department"] = department

        def update_user():
            return db.users.update_one(
                {"userId": user_id},
                {"$set": update_doc}
            )

        result = db.retry_operation(update_user)

        if result.modified_count > 0:
            updated_user = db.users.find_one({"userId": user_id})

            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "Lecturer profile updated successfully",
                    "user": {
                        "userId": updated_user.get("userId"),
                        "name": updated_user.get("name"),
                        "email": updated_user.get("email"),
                        "department": updated_user.get("department"),
                        "role": updated_user.get("role")
                    }
                }
            )
        else:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "No changes made",
                    "user": {
                        "userId": existing_user.get("userId"),
                        "name": existing_user.get("name"),
                        "email": existing_user.get("email"),
                        "department": existing_user.get("department"),
                        "role": existing_user.get("role")
                    }
                }
            )

    except Exception as e:
        logger.error(f"Error updating lecturer profile: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Failed to update profile: {str(e)}"
            }
        )

@app.post("/update-lecturer-courses")
async def update_lecturer_courses(
    request: Request,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        data = await request.json()
        user_id = current_user_id
        courses = data.get("courses", [])

        if not user_id:
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": "userId is required"
                }
            )

        # Get existing user
        def get_user():
            return db.users.find_one({"userId": user_id})

        existing_user = db.retry_operation(get_user)

        if not existing_user:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "detail": "User not found"
                }
            )

        if existing_user.get("role") != "lecturer":
            return JSONResponse(
                status_code=403,
                content={
                    "status": "error",
                    "detail": "Only lecturers can use this endpoint"
                }
            )

        # Validate that all course IDs exist
        for course_id in courses:
            try:
                obj_id = ObjectId(course_id) if isinstance(course_id, str) else course_id
                course = db.courses.find_one({"_id": obj_id})
                if not course:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "status": "error",
                            "detail": f"Course {course_id} not found"
                        }
                    )
            except Exception as e:
                logger.warning(f"Error validating course {course_id}: {str(e)}")
                return JSONResponse(
                    status_code=400,
                    content={
                        "status": "error",
                        "detail": f"Invalid course ID: {course_id}"
                    }
                )

        # Prepare update document
        update_doc = {
            "courses": courses,
            "lastCoursesUpdate": datetime.utcnow()
        }

        def update_user():
            return db.users.update_one(
                {"userId": user_id},
                {"$set": update_doc}
            )

        result = db.retry_operation(update_user)

        if result.modified_count > 0:
            updated_user = db.users.find_one({"userId": user_id})

            # Fetch full course details
            courses_list = []
            for course_id in updated_user.get("courses", []):
                try:
                    obj_id = ObjectId(course_id) if isinstance(course_id, str) else course_id
                    course = db.courses.find_one({"_id": obj_id})
                    if course:
                        courses_list.append({
                            "code": course.get("code", ""),
                            "name": course.get("title", ""),
                            "id": str(course.get("_id", "")),
                            "credits": course.get("credits")
                        })
                except Exception as e:
                    logger.warning(f"Error fetching course {course_id}: {str(e)}")
                    continue

            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "Lecturer courses updated successfully",
                    "courses": courses_list,
                    "count": len(courses_list)
                }
            )
        else:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "No changes made",
                    "courses": [],
                    "count": 0
                }
            )

    except Exception as e:
        logger.error(f"Error updating lecturer courses: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Failed to update courses: {str(e)}"
            }
        )

@app.get("/check-reference-image")
async def check_reference_image(
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        logger.info(f"Checking reference image for user: {current_user_id}")

        ref_file = db.fs.find_one({
            "filename": f"ref_{current_user_id}.jpg"
        })
        exists = ref_file is not None

        logger.info(
            f"Reference image {'found' if exists else 'not found'} "
            f"for user {current_user_id}"
        )
        return {"exists": exists}

    except Exception as e:
        logger.error(f"Error checking reference image: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={"detail": f"Error checking reference image: {str(e)}"}
        )


@app.get("/get-session-status")
async def get_session_status(
    sessionId: str,
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        logger.info(f"Checking status for session: {sessionId}")
        # Input validation
        if not sessionId or sessionId == "null":
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": "Invalid session ID"
                }
            )

        # Find session with retry mechanism
        def get_session():
            session = db.sessions.find_one({"sessionId": sessionId})
            if not session:
                logger.warning(f"No session found with ID: {sessionId}")
                return None
            return session

        session = db.retry_operation(get_session)
        if not session:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "inactive",
                    "message": "No session found",
                    "sessionId": sessionId,
                    "timestamp": datetime.utcnow().isoformat()
                }
            )

        user = db.users.find_one({"userId": current_user_id})
        if not user:
            raise HTTPException(status_code=403, detail="User account not found")

        is_session_host = session.get("hostId") == current_user_id

        if user.get("role") == "lecturer":
            if not is_session_host:
                raise HTTPException(
                    status_code=403,
                    detail="You are not authorized to access this session"
                )

        elif user.get("role") == "student":
            course_code = session.get("courseCode") or session.get("code")
            enrolled_codes = set()

            from bson import ObjectId

            for course_id in user.get("courses", []):
                if not isinstance(course_id, str):
                    continue

                enrolled_codes.add(course_id.strip().casefold())

                try:
                    course = (
                        db.courses.find_one({"_id": ObjectId(course_id)})
                        if len(course_id) == 24 else None
                    )
                except Exception:
                    course = None

                if not course:
                    course = db.courses.find_one({"code": course_id})

                if course and course.get("code"):
                    enrolled_codes.add(str(course["code"]).strip().casefold())

            if (
                not course_code
                or str(course_code).strip().casefold() not in enrolled_codes
            ):
                raise HTTPException(
                    status_code=403,
                    detail="You are not enrolled in this session's course"
                )
        else:
            raise HTTPException(status_code=403, detail="Invalid account role")

        session_status = session.get("status", "unknown")
        is_active = session_status == "active"

        # Get time limit and created_at
        time_limit = session.get("timeLimit")
        created_at = session.get("created_at") or session.get("createdAt")
        now_utc = datetime.now(timezone.utc)

        # Calculate session expiry if time limit exists
        if is_active and time_limit is not None and created_at:
            try:
                # Convert created_at to datetime if it's a string
                if isinstance(created_at, str):
                    created_at_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                else:
                    created_at_dt = created_at

                if created_at_dt.tzinfo is None:
                    created_at_dt = created_at_dt.replace(tzinfo=timezone.utc)

                # Calculate expiry time
                expire_time = created_at_dt + timedelta(minutes=int(time_limit))

                # If session has expired, end it automatically
                if now_utc >= expire_time and is_session_host:
                    logger.info(f"Session {sessionId} expired by time limit")

                    # Update session status
                    def end_session():
                        # Get final attendance count
                        attendee_count = count_present_attendance(db, sessionId)

                        # Update session document
                        result = db.sessions.update_one(
                            {"sessionId": sessionId},
                            {
                                "$set": {
                                    "status": "completed",
                                    "isActive": False,
                                    "endTime": now_utc.isoformat(),
                                    "endedDueToTimeLimit": True,
                                    "absenceFinalizationStatus": "pending",
                                    "absenceFinalizationQueuedAt": now_utc,
                                    "attendeeCount": attendee_count,
                                    "lastUpdated": now_utc
                                }
                            }
                        )

                        # Update all attendance records for this session
                        db.attendance.update_many(
                            {"sessionId": sessionId},
                            {
                                "$set": {
                                    "sessionEndTime": now_utc.isoformat(),
                                    "status": "completed",
                                    "lastUpdated": now_utc
                                }
                            }
                        )

                        return result.modified_count > 0

                    session_ended = db.retry_operation(end_session)
                    if session_ended:
                        is_active = False
                        session_status = "completed"
                        session = db.retry_operation(get_session)  # Get updated session data
            except Exception as e:
                logger.error(f"Error processing time limit: {str(e)}")
                # Continue with regular session status check

        # If session is not active, return inactive response
        if not is_active:
            def to_iso(val):
                if isinstance(val, datetime):
                    return val.isoformat()
                elif isinstance(val, str):
                    return val
                return None

            return JSONResponse(
                status_code=200,
                content={
                    "status": session_status,
                    "sessionId": sessionId,
                    "hostId": session.get("hostId"),
                    "hostName": session.get("hostName", "Unknown"),
                    "classTitle": session.get("classTitle"),
                    "isActive": False,
                    "startTime": to_iso(session.get("startTime")),
                    "endTime": to_iso(session.get("endTime")),
                    "message": f"Session exists but is not active (status: {session_status})",
                    "endedDueToTimeLimit": session.get("endedDueToTimeLimit", False),
                    "downloadUrl": f"/download-attendance/{sessionId}"
                }
            )

        # Get attendance count for active session
        def get_attendance_count():
            return count_present_attendance(db, sessionId)

        attendee_count = db.retry_operation(get_attendance_count)

        # Calculate remaining time if time limit exists
        remaining_time = None
        if time_limit and created_at:
            try:
                if isinstance(created_at, str):
                    created_at_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                else:
                    created_at_dt = created_at

                if created_at_dt.tzinfo is None:
                    created_at_dt = created_at_dt.replace(tzinfo=timezone.utc)

                expire_time = created_at_dt + timedelta(minutes=int(time_limit))
                remaining_time = int((expire_time - now_utc).total_seconds())
            except Exception as e:
                logger.error(f"Error calculating remaining time: {str(e)}")
                # Continue without remaining time if calculation fails

        response_data = {
            "status": "active",
            "sessionId": sessionId,
            "hostId": session.get("hostId"),
            "hostName": session.get("hostName", "Unknown"),
            "startTime": session.get("startTime"),
            "attendeeCount": attendee_count,
            "isActive": True,
            "classTitle": session.get("classTitle"),
            "timeLimit": time_limit,
            "remainingTime": remaining_time,
            "created_at": created_at,
            "downloadUrl": f"/download-attendance/{sessionId}" if attendee_count > 0 else None,
            "endedDueToTimeLimit": session.get("endedDueToTimeLimit", False)
        }

        logger.info(f"Session status response prepared for: {sessionId}")
        return JSONResponse(status_code=200, content=response_data)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error checking session status: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error checking session status: {str(e)}"
            }
        )

@app.post("/check-role-selection")
async def check_role_selection(current_user_id: str = Depends(get_current_user_id)):
    user_id = current_user_id
    try:
        # Check if user already has a role
        def get_user():
            return db.users.find_one({"userId": user_id})

        user = db.retry_operation(get_user)

        if not user:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "detail": "User not found - needs initialization",
                    "needsRoleSelection": True,
                    "role": None,
                    "roleData": None
                }
            )

        role_data = {}
        if user.get("role") == "student":
            # For students, check if registration is complete
            is_registered = user.get("isRegistered", False)
            has_reference = db.fs.exists({"filename": f"ref_{user_id}.jpg"})

            role_data = {
                "isRegistered": is_registered or has_reference,
                "hasReferenceImage": has_reference,
                "registrationComplete": is_registered and has_reference,
                "nextStep": "registration" if not (is_registered and has_reference) else "home"
            }
        elif user.get("role") == "lecturer":
            # For lecturers, check if they have any sessions
            sessions_count = db.sessions.count_documents({"hostId": user_id})
            role_data = {
                "isRegistered": True,  # Lecturers don't need extra registration
                "sessionsCount": sessions_count,
                "nextStep": "home"
            }

        return {
            "status": "success",
            "role": user.get("role"),
            "needsRoleSelection": False,
            "roleData": role_data
        }

    except Exception as e:
        logger.error(f"Error checking role selection: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error checking role selection: {str(e)}",
                "needsRoleSelection": True
            }
        )

# Global handler for all OPTIONS requests to support CORS preflight
# --- NEW ENDPOINT: Delete attendance session and records ---
@app.post("/delete-attendance")
async def delete_attendance(request: Request, current_user_id: str = Depends(get_current_user_id)):
    try:
        data = await request.json()
        session_id = data.get("sessionId")
        user_id = current_user_id
        if not session_id:
            return JSONResponse(status_code=400, content={"status": "error", "detail": "Missing sessionId"})

        # Check user is lecturer and host of session
        user = db.users.find_one({"userId": user_id})
        if not user or user.get("role") != "lecturer":
            return JSONResponse(status_code=403, content={"status": "error", "detail": "Unauthorized: Only lecturers can delete attendance sessions."})

        session = db.sessions.find_one({"sessionId": session_id})
        if not session:
            return JSONResponse(status_code=404, content={"status": "error", "detail": "Session not found."})
        if session.get("hostId") != user_id:
            return JSONResponse(status_code=403, content={"status": "error", "detail": "Unauthorized: Only the host can delete this session."})

        # Delete attendance records
        attendance_result = db.attendance.delete_many({"sessionId": session_id})
        # Delete session
        session_result = db.sessions.delete_one({"sessionId": session_id})

        logger.info(f"Deleted session {session_id} and {attendance_result.deleted_count} attendance records.")
        return JSONResponse(status_code=200, content={
            "status": "success",
            "message": "Attendance session and records deleted successfully",
            "deletedRecords": attendance_result.deleted_count
        })
    except Exception as e:
        logger.error(f"Error deleting attendance: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(status_code=500, content={"status": "error", "detail": f"Error deleting attendance: {str(e)}"})


app.include_router(attendance_router, tags=["attendance"])
app.include_router(admin_sessions_router, tags=["admin", "sessions"])
app.include_router(schedule_router, tags=["schedule"])
app.include_router(auth_router, tags=["auth"])
app.include_router(courses_router, tags=["courses", "departments", "levels"])

from fastapi import Query
from datetime import datetime, timedelta

@app.get("/session-stats")
async def session_stats(
    sessionId: str = Query(...),
    current_user_id: str = Depends(get_current_user_id)
):
    try:
        # Get session info first
        session = db.sessions.find_one({"sessionId": sessionId})
        if not session:
            return {
                "activeStudents": 0,
                "recentStudents": [],
                "message": "Session not found"
            }

        if session.get("hostId") != current_user_id:
            return JSONResponse(
                status_code=403,
                content={"detail": "You are not authorized to view these session statistics"}
            )

        # Count active students
        active_students = count_present_attendance(db, sessionId)

        # Get recent students (last 10, or last 5 minutes)
        five_minutes_ago = datetime.utcnow() - timedelta(minutes=5)
        recent = list(
            db.attendance.find(
                {**present_attendance_query(sessionId), "timestamp": {"$gte": five_minutes_ago}}
            )
            .sort("timestamp", -1)
            .limit(10)
        )

        # Only show full name present
        recent_students = [
            {"name": r.get("name", "")}
            for r in recent
        ]

        return {
            "activeStudents": active_students,
            "recentStudents": recent_students,
            "classTitle": session.get("classTitle"),  # Include class title in response
            "sessionCode": session.get("sessionCode")  # Include session code
        }
    except Exception as e:
        logger.error(f"Error fetching session stats: {str(e)}")
        return {
            "activeStudents": 0,
            "recentStudents": [],
            "error": str(e)
        }

# ===== ADMIN USER MANAGEMENT ENDPOINTS =====

@app.get("/get-all-users")
async def get_all_users(request: Request, skip: int = 0, limit: int = 10, role: str = None, search: str = None):
    require_admin(request)
    try:
        query = {}

        # Filter by role
        if role and role != "all":
            query["role"] = role

        # Filter by search term (searches multiple fields)
        if search and search.strip():
            search_lower = search.strip().lower()
            query["$or"] = [
                {"name": {"$regex": search_lower, "$options": "i"}},
                {"email": {"$regex": search_lower, "$options": "i"}},
                {"userId": {"$regex": search_lower, "$options": "i"}},
                {"department": {"$regex": search_lower, "$options": "i"}},
                {"role": {"$regex": search_lower, "$options": "i"}},
            ]

        def count_users():
            return db.users.count_documents(query)

        def get_users():
            return list(db.users.find(query).skip(skip).limit(limit))

        total = db.retry_operation(count_users)
        users_data = db.retry_operation(get_users)

        users_list = []
        for user in users_data:
            registered_at = user.get("registeredAt")
            last_updated = user.get("lastUpdated")

            # Convert datetime objects to ISO format strings
            if hasattr(registered_at, 'isoformat'):
                registered_at = registered_at.isoformat()
            if hasattr(last_updated, 'isoformat'):
                last_updated = last_updated.isoformat()

            users_list.append({
                "_id": str(user.get("_id", "")),
                "userId": user.get("userId", ""),
                "name": user.get("name", "Unknown"),
                "email": user.get("email", ""),
                "role": user.get("role", "student"),
                "department": user.get("department", ""),
                "isRestricted": user.get("isRestricted", False),
                "registeredAt": registered_at,
                "lastUpdated": last_updated
            })

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "data": users_list,
                "total": total,
                "skip": skip,
                "limit": limit,
                "search": search
            }
        )
    except Exception as e:
        logger.error(f"Error fetching users: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error retrieving users: {str(e)}"
            }
        )

@app.post("/admin/restrict-user")
async def restrict_user(request: Request):
    require_admin(request)
    try:
        data = await request.json()
        user_id = data.get("userId")
        restrict = data.get("restrict", True)

        if not user_id:
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": "userId is required"
                }
            )

        def get_user():
            return db.users.find_one({"userId": user_id})

        user = db.retry_operation(get_user)
        if not user:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "detail": "User not found"
                }
            )

        def update_user():
            return db.users.update_one(
                {"userId": user_id},
                {"$set": {
                    "isRestricted": restrict,
                    "lastUpdated": datetime.utcnow()
                }}
            )

        result = db.retry_operation(update_user)

        action = "restricted" if restrict else "unrestricted"
        logger.info(f"User {user_id} has been {action}")

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": f"User has been {action} successfully",
                "userId": user_id,
                "isRestricted": restrict
            }
        )
    except Exception as e:
        logger.error(f"Error restricting/unrestricting user: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error updating user: {str(e)}"
            }
        )

@app.post("/admin/delete-user")
async def delete_user(request: Request):
    require_admin(request)
    try:
        data = await request.json()
        user_id = data.get("userId")

        if not user_id:
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "detail": "userId is required"
                }
            )

        def get_user():
            return db.users.find_one({"userId": user_id})

        user = db.retry_operation(get_user)
        if not user:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "detail": "User not found"
                }
            )

        # Delete user from Clerk if they have a Clerk ID
        clerk_id = user.get("clerkId") or user_id
        if not delete_clerk_user(clerk_id):
            logger.error(
                "Aborting VMeet user deletion because Clerk deletion failed"
            )
            return JSONResponse(
                status_code=502,
                content={
                    "status": "error",
                    "detail": "Could not delete the user's authentication account. No VMeet data was deleted."
                }
            )

        # Delete user from database
        def delete_user_db():
            return db.users.delete_one({"userId": user_id})

        result = db.retry_operation(delete_user_db)

        # Delete all face-reference files using their actual GridFS IDs.
        try:
            face_files = list(
                db.fs.find({"filename": f"ref_{user_id}.jpg"})
            )
            for face_file in face_files:
                db.fs.delete(face_file._id)
        except Exception as e:
            logger.warning(
                f"Could not delete all face images for user {user_id}: {str(e)}"
            )

        logger.info(f"User {user_id} has been deleted from both MongoDB and Clerk")

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "User has been deleted successfully",
                "userId": user_id
            }
        )
    except Exception as e:
        logger.error(f"Error deleting user: {str(e)}")
        logger.error(traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "detail": f"Error deleting user: {str(e)}"
            }
        )
