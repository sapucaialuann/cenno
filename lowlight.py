"""
Low-light support for the camera pipeline.

Why this file exists
--------------------
MediaPipe's palm detector is trained on well-lit frames.  In a dim room the
camera hands us an underexposed, noisy, orange-tinted frame and the
detector's confidence collapses: the hand does not show up at all, or it
shows up for one frame and then vanishes.  Nothing downstream can fix that,
because the spell engine never receives a hand to look at.

So the fix lives upstream of the model, in two halves:

  image side   White balance -> gamma lift -> denoise -> CLAHE.  The frame
               the detector sees then looks like the frame it was trained on.
               Applied only when the scene is really dim, so a bright room
               goes through untouched and nothing changes for the people who
               do not need it.

  policy side  A dim / bright state machine (with hysteresis, so the app
               does not flip between two modes while the light changes), the
               detection and tracking confidences to use in each state, how
               many frames a detection has to repeat before it is trusted,
               and how long the engine keeps the last pose through a dropout.

Everything here is pure: a frame in, a frame and some numbers out.  No
camera, no MediaPipe, no OS calls, so it can be measured anywhere.
"""

import numpy as np
import cv2


# --- when is a scene "dim"?  mean frame luminance, 0-255 ---
DIM_LUMA = 105.0          # below this the scene counts as dim
BRIGHT_LUMA = 145.0       # above this it counts as bright again (hysteresis)

# --- image fix ---
WB_MIN_CHANNEL = 12.0     # below this a channel carries no information
WB_MAX_GAIN = 2.5         # cap on the per-channel gain
GAMMA_DARK = 0.45         # gamma at the bottom of the range (strong lift)
GAMMA_MID = 0.80          # gamma at DIM_LUMA (mild lift)
CLAHE_CLIP = 2.0
CLAHE_TILES = 8
DENOISE_DIAMETER = 5

# --- detector policy ---
DETECT_CONF_BRIGHT = 0.60     # what the app used before
DETECT_CONF_DIM = 0.35
TRACK_CONF_BRIGHT = 0.50
TRACK_CONF_DIM = 0.30
CONFIRM_FRAMES_DIM = 2        # frames in a row before a dim detection counts
GRACE_BRIGHT = 0.15           # seconds the engine keeps the pose through a gap
GRACE_DIM = 0.40              # dim scenes drop the hand for longer

# --- camera ---
EXPOSURE_SECONDS = 0.08       # a slower shutter gives a brighter frame


# =============================================================================
# Image side
# =============================================================================

def luma(frame):
    """Mean luminance of a BGR frame, 0-255."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return 0.0
    return float(np.mean(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)))


def white_balance(frame):
    """Gray-world white balance.

    A warm lamp (an abajour is around 2700 K) leaves the frame orange: the
    blue channel is nearly empty and the skin tone the detector was trained
    on is far away from what it sees.  Scaling the three channels so they
    carry the same energy puts the colour back where the detector expects it.
    """
    means = frame.reshape(-1, 3).mean(axis=0)          # B, G, R
    if means.min() < WB_MIN_CHANNEL:
        return frame          # too dark to balance: the gains would be noise
    target = means.mean()
    gains = np.clip(target / means, 1.0 / WB_MAX_GAIN, WB_MAX_GAIN)
    out = frame.astype(np.float32) * gains.astype(np.float32)
    return np.clip(out, 0, 255).astype(np.uint8)


def gamma_lift(frame, gamma):
    """Lift the shadows.  gamma < 1 brightens, gamma > 1 darkens."""
    lut = np.array([((i / 255.0) ** gamma) * 255.0 for i in range(256)],
                   dtype=np.uint8)
    return cv2.LUT(frame, lut)


def gamma_for(luma_value):
    """Stronger lift the darker the room is."""
    t = max(0.0, min(1.0, luma_value / DIM_LUMA))
    return GAMMA_DARK + (GAMMA_MID - GAMMA_DARK) * t


def denoise(frame):
    """Bilateral filter: smooths the sensor noise the brightness lift would
    otherwise amplify, but keeps the edges of the hand."""
    return cv2.bilateralFilter(frame, DENOISE_DIAMETER, 40, 40)


def local_contrast(frame):
    """CLAHE on the lightness channel.

    The palm detector keys on local contrast (the shape of the hand against
    the background), not on absolute brightness.  In a dim room the global
    histogram is crushed into a few levels and that shape is gone; CLAHE
    spreads the levels out locally and gives it back.
    """
    clahe = cv2.createCLAHE(clipLimit=CLAHE_CLIP, tileGridSize=(CLAHE_TILES,
                                                                CLAHE_TILES))
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    lab[:, :, 0] = clahe.apply(lab[:, :, 0])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def enhance(frame, luma_value=None):
    """The frame the detector should see in a dim room."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return frame
    if luma_value is None:
        luma_value = luma(frame)
    out = white_balance(frame)
    out = gamma_lift(out, gamma_for(luma_value))
    out = denoise(out)
    return local_contrast(out)


def prepare(frame, policy):
    """The frame to hand to the detector.

    In a bright room this is the frame itself, untouched - the app behaves
    exactly as it did before this file existed.
    """
    if not policy.dim:
        return frame
    return enhance(frame)


# =============================================================================
# Policy side
# =============================================================================

class DimPolicy:
    """Decides whether the room is dim, and what the detector should be told.

    Hysteresis (DIM_LUMA to enter, BRIGHT_LUMA to leave) keeps a scene that
    sits near the threshold from flipping modes on every frame.
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.dim = False
        self.luma = 255.0

    def update(self, luma_value):
        """Feed the scene brightness in; returns True when the scene is dim."""
        self.luma = luma_value
        if not self.enabled:
            self.dim = False
            return False
        if self.dim:
            if luma_value > BRIGHT_LUMA:
                self.dim = False
        elif luma_value < DIM_LUMA:
            self.dim = True
        return self.dim

    @property
    def detection_confidence(self):
        return DETECT_CONF_DIM if self.dim else DETECT_CONF_BRIGHT

    @property
    def tracking_confidence(self):
        return TRACK_CONF_DIM if self.dim else TRACK_CONF_BRIGHT

    @property
    def confirm_frames(self):
        """How many frames in a row a detection has to repeat to be used."""
        return CONFIRM_FRAMES_DIM if self.dim else 1

    @property
    def grace_seconds(self):
        """How long the engine keeps the last pose through a dropout."""
        return GRACE_DIM if self.dim else GRACE_BRIGHT


# =============================================================================
# Camera side
# =============================================================================

def camera_try_exposure(cap, seconds=EXPOSURE_SECONDS):
    """Best effort: open the shutter for a dim room.

    A slower shutter means a brighter frame, and it is the one thing the
    camera can do that no amount of post-processing can.  Cameras (and the
    AVFoundation backend in particular) ignore what they do not support, so
    every step is verified by reading the value back, and the caller watches
    the resulting brightness and reverts if it got worse.
    """
    try:
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0)
        if not cap.set(cv2.CAP_PROP_EXPOSURE, seconds):
            return False
        got = cap.get(cv2.CAP_PROP_EXPOSURE)
        return 0.0005 < got < 2.0
    except Exception:
        return False


def camera_restore_exposure(cap):
    """Give the shutter back to the camera."""
    try:
        cap.set(cv2.CAP_PROP_EXPOSURE, 0)
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
    except Exception:
        pass
