import os
import sys
from collections import deque
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
YOLOV7_DIR = os.path.join(BASE_DIR, "yolov7")
if YOLOV7_DIR not in sys.path:
    sys.path.insert(0, YOLOV7_DIR)

from utils.datasets import letterbox
from utils.general import non_max_suppression_kpt
from utils.plots import output_to_keypoint

SEQUENCE_LENGTH = 60
NUM_KEYPOINTS = 17
FEATURES_PER_KEYPOINT = 3
INPUT_SIZE = 51
NUM_CLASSES = 5

CLASS_NAMES = [
    "jumpingjack",
    "other",
    "pushup",
    "situp",
    "squat",
]

DISPLAY_NAMES = {
    "jumpingjack": "Jumping Jack",
    "other": "NO EXERCISE",
    "pushup": "Push-up",
    "situp": "Sit-up",
    "squat": "Squat",
}


class TemporalBlock(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, kernel_size: int = 3, dilation: int = 1, dropout: float = 0.2):
        super().__init__()
        padding = (kernel_size - 1) * dilation
        self.conv1 = nn.Conv1d(in_channels, out_channels, kernel_size, padding=padding, dilation=dilation)
        self.bn1 = nn.BatchNorm1d(out_channels)
        self.relu1 = nn.ReLU()
        self.dropout1 = nn.Dropout(dropout)
        self.conv2 = nn.Conv1d(out_channels, out_channels, kernel_size, padding=padding, dilation=dilation)
        self.bn2 = nn.BatchNorm1d(out_channels)
        self.relu2 = nn.ReLU()
        self.dropout2 = nn.Dropout(dropout)
        self.downsample = nn.Conv1d(in_channels, out_channels, kernel_size=1) if in_channels != out_channels else None
        self.relu = nn.ReLU()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        residual = x if self.downsample is None else self.downsample(x)
        out = self.conv1(x)[:, :, : x.size(2)]
        out = self.dropout1(self.relu1(self.bn1(out)))
        out = self.conv2(out)[:, :, : x.size(2)]
        out = self.dropout2(self.relu2(self.bn2(out)))
        return self.relu(out + residual)


class ExerciseTCN(nn.Module):
    def __init__(self, input_size: int = 51, num_classes: int = 5):
        super().__init__()
        self.tcn = nn.Sequential(
            TemporalBlock(input_size, 64, kernel_size=3, dilation=1, dropout=0.2),
            TemporalBlock(64, 128, kernel_size=3, dilation=2, dropout=0.2),
            TemporalBlock(128, 128, kernel_size=3, dilation=4, dropout=0.2),
        )
        self.pool = nn.AdaptiveAvgPool1d(1)
        self.fc = nn.Linear(128, num_classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x.permute(0, 2, 1)
        x = self.tcn(x)
        x = self.pool(x).squeeze(-1)
        return self.fc(x)


class TCNExerciseRecognizer:
    """Thread-safe(ish) wrapper around YOLOv7-W6-Pose + ExerciseTCN for frame & video inference."""

    def __init__(
        self,
        yolov7_weights: Optional[str] = None,
        tcn_weights: Optional[str] = None,
        device_str: Optional[str] = None,
    ):
        self.device = torch.device(device_str or ("cuda:0" if torch.cuda.is_available() else "cpu"))
        self.yolov7_weights = yolov7_weights or os.path.join(BASE_DIR, "yolov7-w6-pose.pt")
        self.tcn_weights = tcn_weights or os.path.join(BASE_DIR, "tcn_best.pth")

        weights = torch.load(self.yolov7_weights, map_location=self.device, weights_only=False)
        self.pose_model = weights["model"].float().eval().to(self.device)

        self.tcn_model = ExerciseTCN(input_size=INPUT_SIZE, num_classes=NUM_CLASSES).to(self.device)
        state_dict = torch.load(self.tcn_weights, map_location=self.device, weights_only=True)
        self.tcn_model.load_state_dict(state_dict)
        self.tcn_model.eval()

        self.sessions: Dict[str, deque] = {}

    def _preprocess_frame(self, frame: np.ndarray) -> torch.Tensor:
        img = letterbox(frame, 640, stride=64, auto=True)[0]
        img = img[:, :, ::-1].transpose(2, 0, 1)
        img = np.ascontiguousarray(img)
        tensor = torch.from_numpy(img).to(self.device).float() / 255.0
        if tensor.ndimension() == 3:
            tensor = tensor.unsqueeze(0)
        return tensor

    def _extract_keypoints(self, frame: np.ndarray) -> Optional[np.ndarray]:
        tensor = self._preprocess_frame(frame)
        with torch.no_grad():
            output, _ = self.pose_model(tensor)
            output = non_max_suppression_kpt(
                output,
                0.25,
                0.65,
                nc=self.pose_model.yaml["nc"],
                nkpt=self.pose_model.yaml["nkpt"],
                kpt_label=True,
            )
            output = output_to_keypoint(output)

        if output is None or len(output) == 0:
            return None

        # Use the highest-confidence person detection (first row)
        kpts = output[0, 7:].reshape(NUM_KEYPOINTS, FEATURES_PER_KEYPOINT)
        return kpts.astype(np.float32)

    def _predict_sequence(self, seq: List[np.ndarray]) -> Tuple[str, str, float, Dict[str, float]]:
        arr = np.array(seq, dtype=np.float32).reshape(1, SEQUENCE_LENGTH, INPUT_SIZE)
        tensor = torch.from_numpy(arr).to(self.device)
        with torch.no_grad():
            logits = self.tcn_model(tensor)
            probs = F.softmax(logits, dim=1)[0].cpu().numpy()

        idx = int(np.argmax(probs))
        label = CLASS_NAMES[idx]
        display = DISPLAY_NAMES[label]
        conf = float(probs[idx])
        prob_map = {CLASS_NAMES[i]: float(probs[i]) for i in range(NUM_CLASSES)}
        return label, display, conf, prob_map

    def process_frame(self, frame_bgr: np.ndarray, session_id: str = "default", reset: bool = False) -> Dict:
        if reset or session_id not in self.sessions:
            self.sessions[session_id] = deque(maxlen=SEQUENCE_LENGTH)

        buf = self.sessions[session_id]
        kpts = self._extract_keypoints(frame_bgr)
        if kpts is not None:
            buf.append(kpts.flatten())

        if len(buf) < SEQUENCE_LENGTH:
            return {
                "exercise": "Buffering",
                "display_name": f"Buffering ({len(buf)}/{SEQUENCE_LENGTH})",
                "confidence": 0.0,
                "frames_buffered": len(buf),
                "sequence_length": SEQUENCE_LENGTH,
                "pose_detected": kpts is not None,
                "probabilities": {},
            }

        label, display, conf, prob_map = self._predict_sequence(list(buf))
        return {
            "exercise": label,
            "display_name": display,
            "confidence": conf,
            "frames_buffered": len(buf),
            "sequence_length": SEQUENCE_LENGTH,
            "pose_detected": kpts is not None,
            "probabilities": prob_map,
        }

    def analyze_video_frames(self, frames_bgr: List[np.ndarray]) -> Dict:
        buf: deque = deque(maxlen=SEQUENCE_LENGTH)
        predictions: List[Tuple[str, float]] = []

        for frame in frames_bgr:
            kpts = self._extract_keypoints(frame)
            if kpts is not None:
                buf.append(kpts.flatten())
            if len(buf) == SEQUENCE_LENGTH:
                label, _, conf, _ = self._predict_sequence(list(buf))
                if label != "other":
                    predictions.append((label, conf))

        if not predictions:
            return {
                "exercise": "other",
                "display_name": "NO EXERCISE",
                "confidence": 0.0,
                "total_frames": len(frames_bgr),
            }

        counts: Dict[str, List[float]] = {}
        for label, conf in predictions:
            counts.setdefault(label, []).append(conf)

        best_label = max(counts.keys(), key=lambda k: len(counts[k]))
        avg_conf = float(np.mean(counts[best_label]))
        return {
            "exercise": best_label,
            "display_name": DISPLAY_NAMES.get(best_label, best_label),
            "confidence": avg_conf,
            "total_frames": len(frames_bgr),
        }

