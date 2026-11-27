# Image model integration

The image endpoint runs the EfficientNet-B0 ensemble from `SHUBHAMJoshi22/image-detector` at commit `4e55d5681c5a0f8f9fa95525b0efe30a3d150c95`. It crops the largest face with MTCNN at margins 20 and 36, includes mirrored crops, and uses the source detector’s score fusion and class mapping. When no face is found, it processes the resized image.

The ensemble loads `fine_tuned_v1.pt`, `fine_tuned.pt`, and `best_model.pt` from the existing `models/` directory. To use another checkpoint directory, set `IMAGE_MODEL_DIR` in the backend environment. All three checkpoints must load before a prediction is served. Install the existing backend dependencies with `pip install -r requirements.txt`.

## API

`POST /analyze/image` accepts an authenticated multipart upload with the field name `file`. Supported extensions are JPG, JPEG, and PNG; the existing 50 MB upload limit applies. A successful analysis also saves the image to the user's upload history.

The response includes the upload record, predicted class, confidence percentage, real and fake probabilities, and a threat level. Image analysis requires PyTorch, torchvision, Pillow, and facenet-pytorch; the server still starts without them, but the endpoint returns `503` with setup guidance when the runtime or model weights are unavailable.
