"""Grad-CAM overlays for the primary image EfficientNet-B0 checkpoint."""

import base64
from threading import get_ident

import cv2
import numpy as np
import torch


def _face_crop_bounds(image_size, box, crop_size, crop_margin):
    width, height = image_size
    if box is None:
        return 0, 0, width, height

    # Match facenet_pytorch's extract_face margin, clipping, and integer bounds.
    left, top, right, bottom = box
    pad_x = crop_margin * (right - left) / (crop_size - crop_margin) / 2
    pad_y = crop_margin * (bottom - top) / (crop_size - crop_margin) / 2
    return (
        int(max(left - pad_x, 0)),
        int(max(top - pad_y, 0)),
        int(min(right + pad_x, width)),
        int(min(bottom + pad_y, height)),
    )


def generate_gradcam(model, face_input, fake_idx, image, face_box, *, crop_size, crop_margin, overlay_box=None):
    """Explain the FAKE logit for one unflipped input and overlay it on the source image."""
    activation = None
    request_thread = get_ident()

    def capture_activation(_module, _inputs, output):
        nonlocal activation
        if get_ident() == request_thread:
            activation = output

    hook = model.features[-1].register_forward_hook(capture_activation)
    try:
        with torch.enable_grad():
            # The prediction batch was created inside torch.inference_mode().
            logits = model(face_input.clone())
            (gradients,) = torch.autograd.grad(logits[0, fake_idx], activation)

        weights = gradients.mean(dim=(2, 3), keepdim=True)
        cam = (weights * activation.detach()).sum(dim=1)[0].relu().float()
        cam = cam - cam.min()
        peak = cam.max()
        if peak > 0:
            cam = cam / peak
        heatmap = cam.cpu().numpy()
    finally:
        hook.remove()
        model.zero_grad(set_to_none=True)

    left, top, right, bottom = _face_crop_bounds(image.size, face_box, crop_size, crop_margin)
    resized = cv2.resize(heatmap, (right - left, bottom - top), interpolation=cv2.INTER_LINEAR)
    if overlay_box is not None:
        x1, y1, x2, y2 = overlay_box
        resized = resized[y1 - top:y2 - top, x1 - left:x2 - left]
        left, top, right, bottom = overlay_box
    colors = cv2.applyColorMap(np.rint(resized * 255).astype(np.uint8), cv2.COLORMAP_JET)
    overlay = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    region = overlay[top:bottom, left:right]
    cv2.addWeighted(region, 0.55, colors, 0.45, 0, dst=region)

    encoded, jpeg = cv2.imencode(".jpg", overlay)
    if not encoded:
        raise ValueError("Could not encode the image Grad-CAM overlay")
    return "data:image/jpeg;base64," + base64.b64encode(jpeg.tobytes()).decode("ascii")
