"""Image ensemble adapted from SHUBHAMJoshi22/image-detector (4e55d568)."""

import base64
import logging
from io import BytesIO

import cv2
import torch
import torch.nn as nn
from PIL import Image, ImageDraw, ImageFont, ImageOps
from torchvision import models, transforms
from facenet_pytorch import MTCNN
from facenet_pytorch.models.utils.detect_face import detect_face, extract_face


IMAGE_SIZE = 224
TRAINING_MARGIN = 24
WIDE_MARGIN = 36
BASE_MARGIN = 20
LEGACY_MIN_FACE_SIZE = 20
MIN_FACE_SIZE = 40
MIN_DETECTION_PROBABILITY = 0.90
MAX_FACES = 8

# The fine-tuning loader switched the original base model's label order.
V1_FAKE_INDEX = 0
FINE_TUNED_FAKE_INDEX = 0
BASE_FAKE_INDEX = 1

FULL_IMAGE_THRESHOLD = 0.80

logger = logging.getLogger(__name__)


def _box_area(box):
    left, top, right, bottom = box[:4]
    return max(0, right - left) * max(0, bottom - top)


def _pixel_box(image_size, box):
    width, height = image_size
    left, top, right, bottom = map(int, box)
    return max(0, left), max(0, top), min(width, right), min(height, bottom)


def _annotate_faces(image, faces):
    annotated = image.copy()
    draw = ImageDraw.Draw(annotated)
    stroke = max(2, round(min(image.size) / 250))
    font = ImageFont.load_default(size=max(12, stroke * 4))
    for face in faces:
        left, top, right, bottom = face["bbox"]
        color = "#d32339" if face["label"] == "FAKE" else "#15803d"
        draw.rectangle((left, top, right - 1, bottom - 1), outline=color, width=stroke)
        label = f"#{face['face_id']}"
        text_left, text_top = left + stroke, top + stroke
        _, _, text_right, text_bottom = draw.textbbox((text_left, text_top), label, font=font)
        draw.rectangle((left, top, text_right + stroke, text_bottom + stroke), fill=color)
        draw.text((text_left, text_top), label, fill="white", font=font)
    with BytesIO() as output:
        annotated.save(output, format="JPEG", quality=90)
        return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


class DeepfakeDetector:
    def __init__(self, model_dir):
        self.device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")

        self.mtcnn = MTCNN(
            image_size=IMAGE_SIZE, margin=TRAINING_MARGIN, keep_all=True, min_face_size=MIN_FACE_SIZE,
            post_process=False, thresholds=[0.5, 0.6, 0.6], device=self.device,
        )

        self.model_v1 = self._load_model(model_dir / "fine_tuned_v1.pt")
        self.model_ft = self._load_model(model_dir / "fine_tuned.pt")
        self.model_base = self._load_model(model_dir / "best_model.pt")

        self.transform = transforms.Compose([
            transforms.Resize((IMAGE_SIZE, IMAGE_SIZE)),
            transforms.ToTensor(),
            transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
        ])

    def _load_model(self, path):
        model = models.efficientnet_b0(weights=None)
        features = model.classifier[1].in_features
        model.classifier = nn.Sequential(nn.Dropout(0.4), nn.Linear(features, 2))
        raw = torch.load(path, map_location="cpu", weights_only=True)
        state = raw.get("state_dict", raw)
        model.load_state_dict({key.removeprefix("model."): value for key, value in state.items()})
        return model.to(self.device).eval()

    def _tensor_to_pil(self, t):
        arr = t.permute(1, 2, 0).cpu().numpy().clip(0, 255).astype("uint8")
        return Image.fromarray(arr)

    def _detect_faces(self, image):
        if min(image.size) < MIN_FACE_SIZE:
            return []
        boxes, probabilities = self.mtcnn.detect(image)
        if boxes is None:
            return []
        valid = [
            box for box, probability in zip(boxes, probabilities)
            if probability >= MIN_DETECTION_PROBABILITY and _box_area(_pixel_box(image.size, box)) > 0
        ]
        valid.sort(key=lambda box: _box_area(_pixel_box(image.size, box)), reverse=True)
        if len(valid) == 1:
            valid[0] = self._legacy_single_face_box(image, valid[0])
        return valid[:MAX_FACES]

    @torch.no_grad()
    def _legacy_single_face_box(self, image, box):
        # A different MTCNN pyramid can shift crop pixels even when it finds the same face.
        # Reuse the original crop for a matching singleton to preserve its scores.
        (legacy_boxes,), _ = detect_face(
            image, LEGACY_MIN_FACE_SIZE, self.mtcnn.pnet, self.mtcnn.rnet, self.mtcnn.onet,
            self.mtcnn.thresholds, self.mtcnn.factor, self.mtcnn.device,
        )
        if len(legacy_boxes) == 0:
            return box
        legacy = max(reversed(legacy_boxes), key=_box_area)[:4].tolist()
        intersection = _box_area((
            max(box[0], legacy[0]), max(box[1], legacy[1]),
            min(box[2], legacy[2]), min(box[3], legacy[3]),
        ))
        union = _box_area(box) + _box_area(legacy) - intersection
        if intersection > 0.5 * union and _box_area(_pixel_box(image.size, legacy)) > 0:
            return legacy
        return box

    def _prepare_face_views(self, image, box):
        face = self._tensor_to_pil(extract_face(image, box, IMAGE_SIZE, TRAINING_MARGIN))
        wide = self._tensor_to_pil(extract_face(image, box, IMAGE_SIZE, WIDE_MARGIN))
        base = self._tensor_to_pil(extract_face(image, box, IMAGE_SIZE, BASE_MARGIN))
        views = [face, ImageOps.mirror(face), wide, ImageOps.mirror(wide), base]
        batch = torch.stack([self.transform(view) for view in views]).to(self.device)
        return batch[:4], batch[4:]

    @staticmethod
    def _view_score(model, batch, fake_index, has_face):
        scores = model(batch).softmax(dim=1)[:, fake_index]
        if not has_face:
            return scores.mean().item()
        # Give the training crop most of the weight while retaining wider blending cues.
        return (0.70 * scores[:2].mean() + 0.30 * scores[2:].mean()).item()

    @staticmethod
    def _fake_confidence(v1, fine_tuned, base, has_face):
        if has_face:
            confidence = 0.60 * v1 + 0.40 * fine_tuned
        else:
            score = 0.55 * v1 + 0.35 * fine_tuned + 0.10 * base
            # Shift the full-image operating point to 0.5.
            fake_evidence = score * (1.0 - FULL_IMAGE_THRESHOLD)
            real_evidence = (1.0 - score) * FULL_IMAGE_THRESHOLD
            confidence = fake_evidence / (fake_evidence + real_evidence)
            confidence = 0.50 + 0.50 * (confidence - 0.50)
        return round(min(max(confidence, 0.01), 0.99), 6)

    def _score_views(self, batch, base_batch, has_face):
        v1 = self._view_score(self.model_v1, batch, V1_FAKE_INDEX, has_face)
        fine_tuned = self._view_score(self.model_ft, batch, FINE_TUNED_FAKE_INDEX, has_face)
        base = self.model_base(base_batch).softmax(dim=1)[0, BASE_FAKE_INDEX].item()
        return self._fake_confidence(v1, fine_tuned, base, has_face)

    def predict(self, input_image):
        result, _, _, _ = self._predict(input_image)
        return result

    def predict_with_gradcam(self, input_image):
        result, image, face_input, face_box = self._predict(input_image)
        gradcam_image = None
        try:
            from image_gradcam import generate_gradcam

            if face_input is None:
                face_input = self.transform(image).unsqueeze(0).to(self.device)
            gradcam_image = generate_gradcam(
                self.model_v1, face_input, V1_FAKE_INDEX, image, face_box,
                crop_size=self.mtcnn.image_size, crop_margin=self.mtcnn.margin,
                overlay_box=_pixel_box(image.size, face_box) if face_box is not None else None,
            )
        except Exception:
            logger.exception("Image Grad-CAM generation failed")
        result["annotated_image"] = None
        if result["faces_detected"] > 1:
            try:
                result["annotated_image"] = _annotate_faces(image, result["faces"])
            except Exception:
                logger.exception("Image face annotation failed")
        return result, gradcam_image

    @torch.inference_mode()
    def _predict(self, input_image):
        if isinstance(input_image, str):
            with Image.open(input_image) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
        elif isinstance(input_image, Image.Image):
            image = ImageOps.exif_transpose(input_image).convert("RGB")
        else:
            image = Image.fromarray(cv2.cvtColor(input_image, cv2.COLOR_BGR2RGB))

        faces = []
        face_input = face_box = None
        fake_conf = 0.50
        boxes = self._detect_faces(image)
        if boxes:
            for face_id, box in enumerate(boxes, start=1):
                batch, base_batch = self._prepare_face_views(image, box)
                face_fake = self._score_views(batch, base_batch, has_face=True)
                face_real = round(1.0 - face_fake, 6)
                faces.append({
                    "face_id": face_id,
                    "bbox": _pixel_box(image.size, box),
                    "label": "FAKE" if face_fake > 0.50 else "REAL",
                    "fake_prob": face_fake,
                    "real_prob": face_real,
                    "confidence": round(max(face_fake, face_real) * 100, 2),
                })
                if face_box is None or face_fake > fake_conf:
                    fake_conf, face_input, face_box = face_fake, batch[:1], box
        elif min(image.size) >= LEGACY_MIN_FACE_SIZE:
            # Keep the original full-image scoring above the legacy minimum size.
            views = [image, ImageOps.mirror(image)]
            batch = torch.stack([self.transform(view) for view in views]).to(self.device)
            fake_conf = self._score_views(batch, batch[:1], has_face=False)
            face_input = batch[:1]

        result = {
            "Label": "FAKE" if fake_conf > 0.50 else "REAL",
            "Real Confidence": round(1.0 - fake_conf, 6),
            "Fake Confidence": fake_conf,
            "faces_detected": len(faces),
            "faces": faces,
        }
        return result, image, face_input, face_box
