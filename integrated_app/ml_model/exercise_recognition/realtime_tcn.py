import sys
import cv2
import torch
import torch.nn as nn
import torch.nn.functional as F
import numpy as np

from collections import deque


# ============================================================
# CONFIGURATION
# ============================================================

YOLOV7_DIR = "yolov7"

YOLOV7_WEIGHTS = "yolov7-w6-pose.pt"

TCN_WEIGHTS = "tcn_best.pth"

SEQUENCE_LENGTH = 60

NUM_KEYPOINTS = 17

FEATURES_PER_KEYPOINT = 3

INPUT_SIZE = 51

NUM_CLASSES = 5


# ============================================================
# DEVICE
# ============================================================

device = torch.device(
    "cuda:0"
    if torch.cuda.is_available()
    else "cpu"
)

print("Device:", device)


# ============================================================
# YOLOv7 IMPORTS
# ============================================================

sys.path.insert(
    0,
    YOLOV7_DIR
)

from utils.datasets import letterbox

from utils.general import (
    non_max_suppression_kpt
)

from utils.plots import (
    output_to_keypoint,
    plot_skeleton_kpts
)


# ============================================================
# CLASS NAMES
#
# These are the same class order used by the exercise
# recognition model.
# ============================================================

CLASS_NAMES = [

    "jumpingjack",

    "other",

    "pushup",

    "situp",

    "squat"

]


DISPLAY_NAMES = {

    "jumpingjack":
        "Jumping Jack",

    "other":
        "NO EXERCISE",

    "pushup":
        "Push-up",

    "situp":
        "Sit-up",

    "squat":
        "Squat"

}


# ============================================================
# YOLOv7-W6-POSE
# ============================================================

print()
print("Loading YOLOv7-W6-Pose...")


weights = torch.load(
    YOLOV7_WEIGHTS,
    map_location=device,
    weights_only=False
)


pose_model = weights["model"]


pose_model.float().eval()


if torch.cuda.is_available():

    pose_model.half()


pose_model.to(
    device
)


print(
    "YOLOv7-W6-Pose loaded"
)


print(
    "Keypoints:",
    pose_model.yaml["nkpt"]
)


# ============================================================
# TEMPORAL BLOCK
#
# EXACT STRUCTURE USED IN YOUR TRAINING CODE
# ============================================================

class TemporalBlock(nn.Module):

    def __init__(
        self,
        in_channels,
        out_channels,
        kernel_size,
        dilation,
        dropout=0.2
    ):

        super().__init__()


        # ----------------------------------------------------
        # Padding
        # ----------------------------------------------------

        padding = (
            kernel_size - 1
        ) * dilation


        # ----------------------------------------------------
        # Conv 1
        # ----------------------------------------------------

        self.conv1 = nn.Conv1d(

            in_channels,

            out_channels,

            kernel_size,

            padding=padding,

            dilation=dilation

        )


        # ----------------------------------------------------
        # BatchNorm 1
        # ----------------------------------------------------

        self.bn1 = nn.BatchNorm1d(
            out_channels
        )


        # ----------------------------------------------------
        # ReLU 1
        # ----------------------------------------------------

        self.relu1 = nn.ReLU()


        # ----------------------------------------------------
        # Dropout 1
        # ----------------------------------------------------

        self.dropout1 = nn.Dropout(
            dropout
        )


        # ----------------------------------------------------
        # Conv 2
        # ----------------------------------------------------

        self.conv2 = nn.Conv1d(

            out_channels,

            out_channels,

            kernel_size,

            padding=padding,

            dilation=dilation

        )


        # ----------------------------------------------------
        # BatchNorm 2
        # ----------------------------------------------------

        self.bn2 = nn.BatchNorm1d(
            out_channels
        )


        # ----------------------------------------------------
        # ReLU 2
        # ----------------------------------------------------

        self.relu2 = nn.ReLU()


        # ----------------------------------------------------
        # Dropout 2
        # ----------------------------------------------------

        self.dropout2 = nn.Dropout(
            dropout
        )


        # ----------------------------------------------------
        # Residual / Downsample
        # ----------------------------------------------------

        if in_channels != out_channels:

            self.downsample = nn.Conv1d(

                in_channels,

                out_channels,

                kernel_size=1

            )

        else:

            self.downsample = None


        # ----------------------------------------------------
        # Final ReLU
        # ----------------------------------------------------

        self.relu = nn.ReLU()


    def forward(
        self,
        x
    ):

        # ----------------------------------------------------
        # Residual
        # ----------------------------------------------------

        residual = x


        # ----------------------------------------------------
        # Conv 1
        # ----------------------------------------------------

        out = self.conv1(
            x
        )


        # ----------------------------------------------------
        # Remove extra padded frames
        #
        # EXACTLY AS TRAINING CODE
        # ----------------------------------------------------

        out = out[
            :,
            :,
            :x.size(2)
        ]


        # ----------------------------------------------------
        # BN + ReLU + Dropout
        # ----------------------------------------------------

        out = self.bn1(
            out
        )

        out = self.relu1(
            out
        )

        out = self.dropout1(
            out
        )


        # ----------------------------------------------------
        # Conv 2
        # ----------------------------------------------------

        out = self.conv2(
            out
        )


        # ----------------------------------------------------
        # Remove extra padding
        # ----------------------------------------------------

        out = out[
            :,
            :,
            :x.size(2)
        ]


        # ----------------------------------------------------
        # BN + ReLU + Dropout
        # ----------------------------------------------------

        out = self.bn2(
            out
        )

        out = self.relu2(
            out
        )

        out = self.dropout2(
            out
        )


        # ----------------------------------------------------
        # Residual projection
        # ----------------------------------------------------

        if self.downsample is not None:

            residual = self.downsample(
                residual
            )


        # ----------------------------------------------------
        # Residual addition
        # ----------------------------------------------------

        out = out + residual


        # ----------------------------------------------------
        # Final ReLU
        # ----------------------------------------------------

        return self.relu(
            out
        )


# ============================================================
# EXERCISE TCN
#
# EXACT ARCHITECTURE FROM YOUR TRAINING CODE
# ============================================================

class ExerciseTCN(nn.Module):

    def __init__(
        self,
        input_size=51,
        num_classes=5
    ):

        super().__init__()


        self.tcn = nn.Sequential(

            # -----------------------------------------------
            # Block 1
            # 51 → 64
            # dilation = 1
            # -----------------------------------------------

            TemporalBlock(

                input_size,

                64,

                kernel_size=3,

                dilation=1,

                dropout=0.2

            ),


            # -----------------------------------------------
            # Block 2
            # 64 → 128
            # dilation = 2
            # -----------------------------------------------

            TemporalBlock(

                64,

                128,

                kernel_size=3,

                dilation=2,

                dropout=0.2

            ),


            # -----------------------------------------------
            # Block 3
            # 128 → 128
            # dilation = 4
            # -----------------------------------------------

            TemporalBlock(

                128,

                128,

                kernel_size=3,

                dilation=4,

                dropout=0.2

            )

        )


        # ----------------------------------------------------
        # Adaptive temporal average pooling
        # ----------------------------------------------------

        self.pool = nn.AdaptiveAvgPool1d(
            1
        )


        # ----------------------------------------------------
        # Classifier
        # ----------------------------------------------------

        self.fc = nn.Linear(

            128,

            num_classes

        )


    def forward(
        self,
        x
    ):

        # Input from realtime code:
        #
        # [B, 60, 51]


        # ----------------------------------------------------
        # Convert:
        #
        # [B,60,51]
        #
        # →
        #
        # [B,51,60]
        #
        # ----------------------------------------------------

        x = x.permute(
            0,
            2,
            1
        )


        # ----------------------------------------------------
        # TCN
        # ----------------------------------------------------

        x = self.tcn(
            x
        )


        # Shape:
        #
        # [B,128,60]


        # ----------------------------------------------------
        # Temporal pooling
        # ----------------------------------------------------

        x = self.pool(
            x
        )


        # Shape:
        #
        # [B,128,1]


        # ----------------------------------------------------
        # Remove final dimension
        # ----------------------------------------------------

        x = x.squeeze(
            -1
        )


        # Shape:
        #
        # [B,128]


        # ----------------------------------------------------
        # Classifier
        # ----------------------------------------------------

        x = self.fc(
            x
        )


        # Shape:
        #
        # [B,5]


        return x


# ============================================================
# CREATE TCN MODEL
# ============================================================

print()
print("Creating TCN model...")


tcn_model = ExerciseTCN(

    input_size=INPUT_SIZE,

    num_classes=NUM_CLASSES

).to(
    device
)


# ============================================================
# LOAD TCN CHECKPOINT
#
# Your exercise-recognition tcn_best.pth was saved using:
#
# torch.save(model.state_dict(), ...)
#
# therefore it is a RAW state_dict.
# ============================================================

print()
print(
    "Loading:",
    TCN_WEIGHTS
)


checkpoint = torch.load(

    TCN_WEIGHTS,

    map_location=device,

    weights_only=False

)


# ------------------------------------------------------------
# Check checkpoint format
# ------------------------------------------------------------

if isinstance(
    checkpoint,
    dict
):

    print(
        "Checkpoint tensors:",
        len(checkpoint)
    )

    print(
        "First keys:"
    )

    for key in list(
        checkpoint.keys()
    )[:10]:

        value = checkpoint[key]

        if hasattr(
            value,
            "shape"
        ):

            print(
                " ",
                key,
                tuple(value.shape)
            )

        else:

            print(
                " ",
                key,
                type(value)
            )


# ============================================================
# LOAD WEIGHTS
# ============================================================

tcn_model.load_state_dict(
    checkpoint,
    strict=True
)


tcn_model.eval()


print()
print(
    "TCN model loaded successfully"
)


# ============================================================
# PRINT MODEL INFORMATION
# ============================================================

total_parameters = sum(

    p.numel()

    for p in tcn_model.parameters()

)


print(
    "Parameters:",
    total_parameters
)


# ============================================================
# VERIFY MODEL WITH DUMMY INPUT
# ============================================================

print()
print(
    "Testing TCN input/output..."
)


dummy_input = torch.zeros(

    1,

    SEQUENCE_LENGTH,

    INPUT_SIZE,

    dtype=torch.float32,

    device=device

)


with torch.no_grad():

    dummy_output = tcn_model(
        dummy_input
    )


print(
    "Dummy input:",
    tuple(dummy_input.shape)
)


print(
    "Dummy output:",
    tuple(dummy_output.shape)
)


if tuple(
    dummy_output.shape
) != (
    1,
    NUM_CLASSES
):

    raise RuntimeError(
        "Unexpected TCN output shape"
    )


print(
    "TCN shape test passed"
)


# ============================================================
# YOLO PREPROCESSING
# ============================================================

def preprocess_frame(
    frame,
    img_size=960
):

    image = letterbox(

        frame,

        img_size,

        stride=64,

        auto=True

    )[0]


    display = image.copy()


    # --------------------------------------------------------
    # BGR → RGB
    # --------------------------------------------------------

    image_rgb = cv2.cvtColor(

        image,

        cv2.COLOR_BGR2RGB

    )


    # --------------------------------------------------------
    # H,W,C → C,H,W
    # --------------------------------------------------------

    image_rgb = image_rgb.transpose(

        2,

        0,

        1

    )


    # --------------------------------------------------------
    # NumPy → Tensor
    # --------------------------------------------------------

    tensor = torch.from_numpy(

        np.ascontiguousarray(
            image_rgb
        )

    ).float() / 255.0


    # --------------------------------------------------------
    # Add batch
    # --------------------------------------------------------

    tensor = tensor.unsqueeze(
        0
    )


    return display, tensor


# ============================================================
# YOLO POSE DETECTION
# ============================================================

@torch.no_grad()
def detect_pose(
    frame
):

    display, tensor = preprocess_frame(
        frame
    )


    tensor = tensor.to(
        device
    )


    if torch.cuda.is_available():

        tensor = tensor.half()


    # --------------------------------------------------------
    # YOLO
    # --------------------------------------------------------

    output, _ = pose_model(
        tensor
    )


    # --------------------------------------------------------
    # NMS
    # --------------------------------------------------------

    output = non_max_suppression_kpt(

        output,

        conf_thres=0.25,

        iou_thres=0.65,

        nc=pose_model.yaml["nc"],

        nkpt=pose_model.yaml["nkpt"],

        kpt_label=True

    )


    # --------------------------------------------------------
    # Convert detections to keypoints
    # --------------------------------------------------------

    keypoints = output_to_keypoint(
        output
    )


    # --------------------------------------------------------
    # No person
    # --------------------------------------------------------

    if len(keypoints) == 0:

        return (
            display,
            None,
            0.0
        )


    # --------------------------------------------------------
    # First detected person
    # --------------------------------------------------------

    person = keypoints[0]


    # YOLO person confidence
    person_confidence = float(
        person[6]
    )


    # --------------------------------------------------------
    # 17 × 3
    #
    # x
    # y
    # confidence
    # --------------------------------------------------------

    pose = person[7:].reshape(

        NUM_KEYPOINTS,

        FEATURES_PER_KEYPOINT

    )


    return (

        display,

        pose.astype(
            np.float32
        ),

        person_confidence

    )


# ============================================================
# SEQUENCE BUFFER
# ============================================================

pose_sequence = deque(

    maxlen=SEQUENCE_LENGTH

)


# ============================================================
# PREDICT SEQUENCE
# ============================================================

@torch.no_grad()
def predict_sequence(
    sequence
):

    # --------------------------------------------------------
    # Need exactly 60 frames
    # --------------------------------------------------------

    if len(sequence) < SEQUENCE_LENGTH:

        return (
            None,
            0.0,
            None
        )


    # --------------------------------------------------------
    # Convert deque
    #
    # [60,17,3]
    # --------------------------------------------------------

    arr = np.asarray(

        sequence,

        dtype=np.float32

    )


    print(
        "\nOriginal sequence:",
        arr.shape
    )


    # --------------------------------------------------------
    # Validate
    # --------------------------------------------------------

    if arr.shape != (

        SEQUENCE_LENGTH,

        NUM_KEYPOINTS,

        FEATURES_PER_KEYPOINT

    ):

        print(
            "Invalid sequence shape:",
            arr.shape
        )

        return (
            None,
            0.0,
            None
        )


    # ========================================================
    # FLATTEN
    #
    # [60,17,3]
    #
    # →
    #
    # [60,51]
    # ========================================================

    arr = arr.reshape(

        SEQUENCE_LENGTH,

        INPUT_SIZE

    )


    print(
        "Flattened sequence:",
        arr.shape
    )


    # ========================================================
    # ADD BATCH
    #
    # [60,51]
    #
    # →
    #
    # [1,60,51]
    # ========================================================

    tensor = torch.from_numpy(
        arr
    ).float().unsqueeze(
        0
    )


    tensor = tensor.to(
        device
    )


    print(
        "TCN input:",
        tuple(tensor.shape)
    )


    # ========================================================
    # MODEL
    # ========================================================

    output = tcn_model(
        tensor
    )


    # ========================================================
    # SOFTMAX
    # ========================================================

    probabilities = torch.softmax(

        output,

        dim=1

    )


    confidence_tensor, prediction_tensor = torch.max(

        probabilities,

        dim=1

    )


    pred_idx = prediction_tensor.item()

    confidence = confidence_tensor.item()


    # --------------------------------------------------------
    # Return probabilities too
    # --------------------------------------------------------

    probability_array = (

        probabilities[0]

        .cpu()

        .numpy()

    )


    return (

        pred_idx,

        confidence,

        probability_array

    )


# ============================================================
# WEBCAM
# ============================================================

print()
print(
    "Opening webcam..."
)


cap = cv2.VideoCapture(
    0

)
if not cap.isOpened():

    raise RuntimeError(
        "Could not open webcam"
    )


# ------------------------------------------------------------
# Optional webcam resolution
# ------------------------------------------------------------

cap.set(
    cv2.CAP_PROP_FRAME_WIDTH,
    1280
)

cap.set(
    cv2.CAP_PROP_FRAME_HEIGHT,
    720
)


# ============================================================
# STATE
# ============================================================

last_prediction = None

last_confidence = 0.0

last_probabilities = None

frame_counter = 0


# ============================================================
# MAIN LOOP
# ============================================================

print()
print(
    "============================================"
)

print(
    "REALTIME TCN EXERCISE RECOGNITION"
)

print(
    "============================================"
)

print(
    "Sequence length:",
    SEQUENCE_LENGTH
)

print(
    "Input features:",
    INPUT_SIZE
)

print(
    "Classes:",
    CLASS_NAMES
)

print()
print(
    "Press Q to quit"
)

print(
    "Press R to reset sequence"
)

print(
    "============================================"
)


while True:


    # ========================================================
    # READ FRAME
    # ========================================================

    ret, frame = cap.read()


    if not ret:

        print(
            "Could not read webcam frame"
        )

        break


    frame_counter += 1


    # ========================================================
    # MIRROR
    # ========================================================

    frame = cv2.flip(
        frame,
        1
    )


    # ========================================================
    # POSE
    # ========================================================

    display, pose, person_confidence = detect_pose(
        frame
    )


    # ========================================================
    # NO PERSON
    # ========================================================

    if pose is None:


        # ----------------------------------------------------
        # Clear sequence
        # ----------------------------------------------------

        pose_sequence.clear()


        last_prediction = None

        last_confidence = 0.0

        last_probabilities = None


        # ----------------------------------------------------
        # Display
        # ----------------------------------------------------

        cv2.putText(

            display,

            "NO PERSON",

            (20, 40),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.8,

            (0, 0, 255),

            2

        )


        cv2.putText(

            display,

            "Sequence cleared",

            (20, 75),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.6,

            (255, 255, 255),

            2

        )


    # ========================================================
    # PERSON FOUND
    # ========================================================

    else:


        # ----------------------------------------------------
        # Draw skeleton
        # ----------------------------------------------------

        plot_skeleton_kpts(

            display,

            pose.reshape(-1),

            3

        )


        # ----------------------------------------------------
        # Add frame
        # ----------------------------------------------------

        pose_sequence.append(
            pose.copy()
        )


        # ----------------------------------------------------
        # Current sequence length
        # ----------------------------------------------------

        sequence_count = len(
            pose_sequence
        )


        # ----------------------------------------------------
        # Person status
        # ----------------------------------------------------

        cv2.putText(

            display,

            "PERSON DETECTED",

            (20, 40),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.7,

            (0, 255, 0),

            2

        )


        cv2.putText(

            display,

            f"Person confidence: "
            f"{person_confidence:.2f}",

            (20, 72),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.55,

            (255, 255, 255),

            2

        )


        cv2.putText(

            display,

            f"Sequence: "
            f"{sequence_count}/"
            f"{SEQUENCE_LENGTH}",

            (20, 103),

            cv2.FONT_HERSHEY_SIMPLEX,

            0.65,

            (255, 255, 255),

            2

        )


        # ====================================================
        # PREDICTION
        # ====================================================

        if sequence_count == SEQUENCE_LENGTH:


            pred_idx, confidence, probabilities = (

                predict_sequence(
                    pose_sequence
                )

            )


            if pred_idx is not None:


                last_prediction = (

                    CLASS_NAMES[
                        pred_idx
                    ]

                )


                last_confidence = confidence


                last_probabilities = probabilities


        # ====================================================
        # DISPLAY PREDICTION
        # ====================================================

        if last_prediction is not None:


            display_name = DISPLAY_NAMES.get(

                last_prediction,

                last_prediction

            )


            # ------------------------------------------------
            # Prediction
            # ------------------------------------------------

            cv2.putText(

                display,

                f"Prediction: "
                f"{display_name}",

                (20, 140),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.75,

                (0, 255, 0),

                2

            )


            # ------------------------------------------------
            # Confidence
            # ------------------------------------------------

            cv2.putText(

                display,

                f"Confidence: "
                f"{last_confidence:.2f}",

                (20, 175),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.65,

                (0, 255, 0),

                2

            )


        else:


            cv2.putText(

                display,

                "Prediction: Waiting...",

                (20, 140),

                cv2.FONT_HERSHEY_SIMPLEX,

                0.7,

                (255, 255, 255),

                2

            )


        # ====================================================
        # PROBABILITIES
        # ====================================================

        if last_probabilities is not None:


            y_start = 215


            for i, class_name in enumerate(
                CLASS_NAMES
            ):


                probability = float(

                    last_probabilities[i]

                )


                text = (

                    f"{class_name}: "
                    f"{probability:.3f}"

                )


                cv2.putText(

                    display,

                    text,

                    (20, y_start + i * 28),

                    cv2.FONT_HERSHEY_SIMPLEX,

                    0.5,

                    (255, 255, 255),

                    1

                )


    # ========================================================
    # INSTRUCTIONS
    # ========================================================

    cv2.putText(

        display,

        "Q: Quit   R: Reset",

        (

            20,

            display.shape[0] - 20

        ),

        cv2.FONT_HERSHEY_SIMPLEX,

        0.55,

        (255, 255, 255),

        1

    )


    # ========================================================
    # SHOW
    # ========================================================

    cv2.imshow(

        "Realtime Exercise Recognition - TCN",

        display

    )


    # ========================================================
    # KEYBOARD
    # ========================================================

    key = cv2.waitKey(
        1
    ) & 0xFF


    # --------------------------------------------------------
    # Quit
    # --------------------------------------------------------

    if key == ord("q"):

        break


    # --------------------------------------------------------
    # Reset
    # --------------------------------------------------------

    if key == ord("r"):

        pose_sequence.clear()

        last_prediction = None

        last_confidence = 0.0

        last_probabilities = None

        print(
            "Sequence reset."
        )


# ============================================================
# CLEANUP
# ============================================================

cap.release()

cv2.destroyAllWindows()


print()
print(
    "Realtime TCN test ended."
)