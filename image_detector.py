"""Adapter for the platform's authenticated image analysis endpoint."""

from io import BytesIO
import os
from pathlib import Path
from threading import Lock


class ImageModelUnavailable(RuntimeError):
    """Raised when the model or its runtime dependencies are unavailable."""


class InvalidImageError(ValueError):
    """Raised when an uploaded file cannot be decoded as an image."""


_model = None
_model_lock = Lock()


def _get_detector():
    global _model
    with _model_lock:
        if _model is None:
            model_dir = Path(os.getenv("IMAGE_MODEL_DIR") or Path(__file__).resolve().parent / "models")
            try:
                from image_ensemble import DeepfakeDetector
                _model = DeepfakeDetector(model_dir)
            except Exception as exc:
                raise ImageModelUnavailable(
                    "Could not load the image detector. Check the backend dependencies "
                    f"and the three image checkpoints in {model_dir}."
                ) from exc
        return _model


def predict_image(image_bytes: bytes) -> dict:
    """Return the team's REAL/FAKE prediction for uploaded image bytes."""
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:
        raise ImageModelUnavailable(
            "Pillow is required for image analysis. Install the backend requirements."
        ) from exc

    try:
        with Image.open(BytesIO(image_bytes)) as source:
            image = source.convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise InvalidImageError("The uploaded file is not a valid image.") from exc

    result, gradcam_image = _get_detector().predict_with_gradcam(image)
    prediction = result["Label"]
    fake_probability = result["Fake Confidence"]
    real_probability = result["Real Confidence"]
    confidence = max(real_probability, fake_probability)

    if fake_probability >= 0.90:
        threat_level = "CRITICAL"
    elif fake_probability >= 0.70:
        threat_level = "HIGH"
    elif fake_probability >= 0.50:
        threat_level = "MEDIUM"
    elif fake_probability >= 0.30:
        threat_level = "LOW"
    else:
        threat_level = "SAFE"

    return {
        "prediction": prediction,
        "confidence": round(confidence * 100, 2),
        "real_probability": round(real_probability, 6),
        "fake_probability": round(fake_probability, 6),
        "threat_level": threat_level,
        "gradcam_image": gradcam_image,
        "faces_detected": result["faces_detected"],
        "faces": result["faces"],
        "annotated_image": result["annotated_image"],
    }
