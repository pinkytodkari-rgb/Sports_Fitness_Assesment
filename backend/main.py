import base64
import os
import sys
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional

import cv2
import mediapipe as mp
import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ML_MODEL_DIR = os.path.join(ROOT_DIR, "ml_model")
EXERCISE_REC_DIR = os.path.join(ML_MODEL_DIR, "exercise_recognition")

for p in (ROOT_DIR, ML_MODEL_DIR, EXERCISE_REC_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from ml_model.exercise_recognition.tcn_inference import TCNExerciseRecognizer
from ml_model.posture_assessment.common.realtime_feature_extractor import extract_features
from ml_model.posture_assessment.pushup_assessment.inference.pushup_inference import PushupInference
from ml_model.posture_assessment.pushup_assessment.inference.rep_counter import PushupCounter
from ml_model.posture_assessment.pushup_assessment.inference.rule_engine import (
    analyze_pose,
    is_valid_pushup_position,
)

app = FastAPI(title="SANDOW Sports Intelligence Backend", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class PushupAssessor:
    """Exercise-specific assessor using PushupInference (TFLite) + RuleEngine + PushupCounter."""

    def __init__(self):
        self.model = PushupInference()
        self.counters: Dict[str, PushupCounter] = {}

    def reset_session(self, session_id: str) -> None:
        self.counters[session_id] = PushupCounter()

    def assess_landmarks(self, landmarks: Any, session_id: str) -> Dict[str, Any]:
        if session_id not in self.counters:
            self.counters[session_id] = PushupCounter()
        counter = self.counters[session_id]

        status = analyze_pose(landmarks)
        valid = is_valid_pushup_position(landmarks)
        features = extract_features(landmarks)
        pred = self.model.predict(features)

        form_correct = bool(pred["correct"] and valid)
        shoulder_y = landmarks[11].y
        hip_y = landmarks[23].y

        reps = counter.update(
            status["elbow_angle"],
            shoulder_y,
            hip_y,
            form_correct,
        )

        feedback_list = list(status.get("feedback", []))
        if not valid and not feedback_list:
            feedback_list.append("Get into a valid pushup plank position")
        elif form_correct and not feedback_list:
            feedback_list.append("Good pushup form!")

        return {
            "valid_position": valid,
            "reps": int(reps),
            "posture_correct": form_correct,
            "confidence": float(pred["confidence"]),
            "rule_score": float(status.get("score", 0)),
            "primary_angle": round(float(status.get("elbow_angle", 0.0)), 1),
            "secondary_angle": round(float(status.get("body_angle", 0.0)), 1),
            "primary_angle_name": "ELBOW",
            "secondary_angle_name": "BODY LINE",
            "feedback": feedback_list,
        }


# Lazy-loaded model singletons
_tcn_recognizer: Optional[TCNExerciseRecognizer] = None
_exercise_assessors: Dict[str, Any] = {}
_assessment_history: List[Dict[str, Any]] = []

mp_pose = mp.solutions.pose
_pose_detector = mp_pose.Pose(
    static_image_mode=False,
    model_complexity=1,
    smooth_landmarks=True,
    min_detection_confidence=0.5,
    min_tracking_confidence=0.5,
)


def get_tcn() -> TCNExerciseRecognizer:
    global _tcn_recognizer
    if _tcn_recognizer is None:
        _tcn_recognizer = TCNExerciseRecognizer()
    return _tcn_recognizer


def get_assessor(exercise_key: str) -> Optional[PushupAssessor]:
    key = exercise_key.lower().replace("-", "").replace("_", "").replace(" ", "")
    if key in ("pushup", "pushups"):
        if "pushup" not in _exercise_assessors:
            _exercise_assessors["pushup"] = PushupAssessor()
        return _exercise_assessors["pushup"]
    # Register additional exercise-specific assessors here later (squat, situp, jumpingjack)
    return None


def decode_base64_image(image_b64: str) -> np.ndarray:
    if "," in image_b64:
        image_b64 = image_b64.split(",", 1)[1]
    img_bytes = base64.b64decode(image_b64)
    arr = np.frombuffer(img_bytes, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("Could not decode base64 image")
    return frame


def serialize_landmarks(landmarks: Any) -> List[Dict[str, float]]:
    return [
        {"x": float(lm.x), "y": float(lm.y), "visibility": float(lm.visibility)}
        for lm in landmarks
    ]


class AnalyzeFrameRequest(BaseModel):
    image: str
    exercise: str = "pushup"
    session_id: str = "session_live"
    reset: bool = False


class SubmitAssessmentRequest(BaseModel):
    athlete_id: str = "ath-1"
    exercise: str
    estimated_reps: int = 0
    overall_score: float = 0.0
    posture_label: str = "Needs Review"
    posture_reason: str = ""
    processing_seconds: float = 0.0
    model_used: str = "ExerciseTCN + PushupInference"
    joint_angles: Optional[Dict[str, Any]] = None
    recommendations: Optional[List[str]] = None
    observations: Optional[List[Dict[str, Any]]] = None
    timeline: Optional[List[Any]] = None


@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "models": {
            "exercise_recognition": "TCN (YOLOv7-W6-Pose + tcn_best.pth)",
            "exercise_assessors": ["pushup (pushup_model.tflite + RuleEngine + PushupCounter)"],
        },
    }


@app.get("/api/models")
def list_models():
    return [
        {
            "id": "tcn-exercise-recognition",
            "name": "ExerciseTCN",
            "backbone": "YOLOv7-W6-Pose",
            "classes": ["jumpingjack", "other", "pushup", "situp", "squat"],
            "status": "ready",
        },
        {
            "id": "pushup-posture-assessment",
            "name": "PushupInference",
            "backbone": "MediaPipe Pose + TFLite",
            "status": "ready",
        },
    ]


@app.post("/api/assessments/analyze-frame")
def analyze_frame(req: AnalyzeFrameRequest):
    if req.reset or not req.image:
        get_tcn().sessions.pop(req.session_id, None)
        assessor = get_assessor(req.exercise)
        if assessor is not None:
            assessor.reset_session(req.session_id)
        if not req.image:
            return {"detected": False, "feedback": "Session reset."}

    try:
        frame_bgr = decode_base64_image(req.image)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image: {exc}")

    # Step 1: Recognise exercise using TCN
    tcn_result = get_tcn().process_frame(frame_bgr, session_id=req.session_id, reset=req.reset)
    detected_ex = tcn_result.get("exercise", "other")
    target_ex = detected_ex if detected_ex not in ("Buffering", "other") else req.exercise

    # Step 2: Run MediaPipe landmarks + exercise-specific posture model
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    mp_res = _pose_detector.process(rgb)

    if not mp_res.pose_landmarks:
        return {
            "detected": False,
            "landmarks": [],
            "feedback": f"Step into the camera frame. ({tcn_result.get('display_name', '')})",
            "detected_exercise": tcn_result.get("display_name", target_ex),
            "tcn_confidence": tcn_result.get("confidence", 0.0),
        }

    landmarks = mp_res.pose_landmarks.landmark
    assessor = get_assessor(target_ex)

    if assessor is None:
        return {
            "detected": True,
            "landmarks": serialize_landmarks(landmarks),
            "primary_angle": 0,
            "secondary_angle": 0,
            "primary_angle_name": "PRIMARY",
            "secondary_angle_name": "SECONDARY",
            "rep_count": 0,
            "valid_reps": 0,
            "invalid_reps": 0,
            "accuracy_score": round(tcn_result.get("confidence", 0.0) * 100.0, 1),
            "feedback": f"Recognised {tcn_result.get('display_name', target_ex)} — posture model not yet added for this exercise.",
            "form_status": "Recognised",
            "detected_exercise": tcn_result.get("display_name", target_ex),
            "tcn_confidence": tcn_result.get("confidence", 0.0),
        }

    if req.reset:
        assessor.reset_session(req.session_id)

    res = assessor.assess_landmarks(landmarks, req.session_id)
    feedback_text = "; ".join(res["feedback"]) if res["feedback"] else "Analyzing form..."

    return {
        "detected": True,
        "landmarks": serialize_landmarks(landmarks),
        "primary_angle": res["primary_angle"],
        "secondary_angle": res["secondary_angle"],
        "primary_angle_name": res["primary_angle_name"],
        "secondary_angle_name": res["secondary_angle_name"],
        "rep_count": res["reps"],
        "valid_reps": res["reps"],
        "invalid_reps": 0,
        "accuracy_score": round(res["confidence"] * 100.0, 1),
        "feedback": feedback_text,
        "form_status": "Correct" if res["posture_correct"] else "Needs Correction",
        "detected_exercise": tcn_result.get("display_name", "Push-up"),
        "tcn_confidence": tcn_result.get("confidence", 0.0),
    }


@app.post("/api/assessments/analyze-video")
async def analyze_video(
    file: UploadFile = File(...),
    exercise: str = Form("Auto-Detect"),
    athlete_id: str = Form("ath-1"),
):
    start_time = time.time()
    suffix = os.path.splitext(file.filename or "video.mp4")[1] or ".mp4"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name

    try:
        cap = cv2.VideoCapture(tmp_path)
        if not cap.isOpened():
            raise HTTPException(status_code=400, detail="Unable to open uploaded video")

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        frames_bgr: List[np.ndarray] = []
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            frames_bgr.append(frame)
        cap.release()

        if not frames_bgr:
            raise HTTPException(status_code=400, detail="Uploaded video has 0 frames")

        # Step 1: Recognise exercise across the video using TCN
        tcn_summary = get_tcn().analyze_video_frames(frames_bgr)
        detected_ex = tcn_summary.get("exercise", "other")
        target_ex = detected_ex if detected_ex != "other" else exercise

        # Step 2: Run exercise-specific model if registered (currently PushupAssessor)
        assessor = get_assessor(target_ex)
        reps = 0
        scores: List[float] = []
        feedback_notes: List[str] = []
        timeline: List[Dict[str, Any]] = []
        detected_frames = 0

        if assessor is not None:
            video_session = f"video-{uuid.uuid4().hex[:8]}"
            assessor.reset_session(video_session)
            with mp_pose.Pose(
                static_image_mode=False,
                model_complexity=1,
                smooth_landmarks=True,
                min_detection_confidence=0.5,
                min_tracking_confidence=0.5,
            ) as video_pose:
                for idx, frame in enumerate(frames_bgr):
                    frame_resized = cv2.resize(frame, (640, 480))
                    rgb = cv2.cvtColor(frame_resized, cv2.COLOR_BGR2RGB)
                    mp_res = video_pose.process(rgb)
                    if mp_res.pose_landmarks:
                        detected_frames += 1
                        res = assessor.assess_landmarks(mp_res.pose_landmarks.landmark, video_session)
                        reps = res["reps"]
                        if res["valid_position"]:
                            scores.append(res["confidence"])
                        feedback_notes.extend(res["feedback"])

                        if idx % max(1, int(fps // 2)) == 0:
                            timeline.append(
                                {
                                    "timestamp": round(idx / fps, 2),
                                    "primary_angle": res["primary_angle"],
                                    "secondary_angle": res["secondary_angle"],
                                    "form_correct": res["posture_correct"],
                                    "feedback": res["feedback"][0] if res["feedback"] else "Good form",
                                }
                            )
        else:
            feedback_notes.append(
                f"TCN recognised '{tcn_summary['display_name']}'. Exercise-specific posture model not yet added for this exercise."
            )

        accuracy_score = round(float(np.mean(scores) * 100.0), 1) if scores else 0.0
        visibility_pct = round((detected_frames / max(1, len(frames_bgr))) * 100.0, 1)
        duration_sec = round(len(frames_bgr) / fps, 2)
        session_id = f"sess-{uuid.uuid4().hex[:8]}"

        return {
            "session_id": session_id,
            "athlete_id": athlete_id,
            "requested_exercise": exercise,
            "detected_exercise": tcn_summary["display_name"],
            "tcn_confidence": round(float(tcn_summary["confidence"]), 4),
            "total_reps": reps,
            "valid_reps": reps,
            "invalid_reps": 0,
            "accuracy_score": accuracy_score,
            "pose_visibility_percent": visibility_pct,
            "duration_seconds": duration_sec,
            "processing_seconds": round(time.time() - start_time, 2),
            "recommendations": list(dict.fromkeys(feedback_notes))[:5]
            or [f"Recognised {tcn_summary['display_name']} via TCN"],
            "timeline": timeline,
            "model_used": "ExerciseTCN + PushupInference",
        }
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/assessments/submit")
def submit_assessment(req: SubmitAssessmentRequest):
    session_id = f"sess-{uuid.uuid4().hex[:8]}"
    record = req.model_dump()
    record["session_id"] = session_id
    record["created_at"] = time.time()
    _assessment_history.append(record)
    return {"session_id": session_id, "status": "saved"}


@app.get("/api/assessments/history/{athlete_id}")
def get_athlete_history(athlete_id: str):
    return [r for r in _assessment_history if r.get("athlete_id") == athlete_id]
