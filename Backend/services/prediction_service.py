import os
# Disable oneDNN scratch buffers and reduce log noise before importing TensorFlow
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"

import gc
import sys
import logging
import threading
import numpy as np
from PIL import Image, ImageOps
import tensorflow as tf

# Configure lightweight logger for memory diagnostics
logger = logging.getLogger("pneumoai.prediction")

# Restrict TensorFlow thread pools to prevent multi-threading memory spikes on Render Free
tf.config.threading.set_intra_op_parallelism_threads(1)
tf.config.threading.set_inter_op_parallelism_threads(1)

from tensorflow.keras.models import load_model
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

BASE_DIR = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))
)

# Fetch model path from environment, falling back to development path
env_model_path = os.getenv("MODEL_PATH", "ml_models/pneumonia_densenet121.keras")
if os.path.isabs(env_model_path):
    MODEL_PATH = env_model_path
else:
    MODEL_PATH = os.path.join(BASE_DIR, env_model_path)


def get_process_memory_mb():
    """Returns current process Resident Set Size (RSS) in MB in a lightweight, cross-platform manner."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
                _fields_ = [
                    ('cb', wintypes.DWORD),
                    ('PageFaultCount', wintypes.DWORD),
                    ('PeakWorkingSetSize', ctypes.c_size_t),
                    ('WorkingSetSize', ctypes.c_size_t),
                    ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                    ('PagefileUsage', ctypes.c_size_t),
                    ('PeakPagefileUsage', ctypes.c_size_t),
                    ('PrivateUsage', ctypes.c_size_t),
                ]
            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            h = kernel32.GetCurrentProcess()
            psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if psapi.GetProcessMemoryInfo(h, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 2)
        else:
            try:
                with open("/proc/self/status", "r") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            return round(float(line.split()[1]) / 1024.0, 2)
            except Exception:
                import resource
                return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def is_gradcam_enabled():
    """Check whether Grad-CAM is enabled via environment variable (default: False)."""
    return os.getenv("ENABLE_GRADCAM", "false").lower() in ("true", "1", "yes")


# Global model cache and reentrant lock to serialize model loading and inference without deadlocks
model = None
conv_model = None
grad_sub_model = None
inference_lock = threading.RLock()


def get_model():
    global model, conv_model, grad_sub_model
    if model is None:
        with inference_lock:
            # Double-checked locking to prevent concurrent loads
            if model is None:
                mem_before = get_process_memory_mb()
                logger.info(f"Loading pneumonia detection model on demand... [RSS before: {mem_before:.2f} MB]")
                # compile=False avoids loading optimizer state, momentum buffers, and training metrics into RAM
                model = load_model(MODEL_PATH, compile=False)
                
                # Only construct Grad-CAM sub-models if Grad-CAM is explicitly enabled
                if is_gradcam_enabled():
                    last_conv_layer_name = "conv5_block16_concat"
                    conv_layer = model.get_layer(last_conv_layer_name)
                    model_input = model.inputs[0] if isinstance(model.inputs, list) else model.input
                    conv_model = tf.keras.models.Model(inputs=model_input, outputs=conv_layer.output)
                    
                    shape = [dim for dim in conv_layer.output.shape[1:]]
                    sub_input = tf.keras.Input(shape=shape)
                    x = model.get_layer('bn')(sub_input)
                    x = model.get_layer('relu')(x)
                    x = model.get_layer('global_average_pooling2d_1')(x)
                    x = model.get_layer('dense_2')(x)
                    sub_output = model.get_layer('dense_3')(x)
                    grad_sub_model = tf.keras.models.Model(inputs=sub_input, outputs=sub_output)
                else:
                    conv_model = None
                    grad_sub_model = None
                
                gc.collect()
                mem_after = get_process_memory_mb()
                logger.info(f"Pneumonia detection model loaded successfully! [RSS after: {mem_after:.2f} MB, Delta: +{mem_after - mem_before:.2f} MB]")
    return model, conv_model, grad_sub_model


def predict_xray(image_path):
    # Serialize inference with thread-lock to eliminate concurrent memory spikes
    with inference_lock:
        mem_start = get_process_memory_mb()
        logger.info(f"Inference started. [Current RSS: {mem_start:.2f} MB]")

        loaded_model, _, _ = get_model()

        # Load and preprocess image within context manager
        with Image.open(image_path) as image:
            image = image.convert("RGB")
            image = image.resize((224, 224))
            image_array = np.array(image, dtype=np.float32) / 255.0
            image_array = np.expand_dims(image_array, axis=0)

        raw_output = None
        try:
            # Direct functional execution: bypasses model.predict() batch adapter and memory buffer allocation
            raw_output = loaded_model(image_array, training=False)
            prediction = float(raw_output[0][0])
        finally:
            # Explicitly release references to temporary array and output tensor
            del image_array
            if raw_output is not None:
                del raw_output
            gc.collect()

        # Training labels:
        # 0 = NORMAL
        # 1 = PNEUMONIA
        if prediction >= 0.5:
            predicted_class = "PNEUMONIA"
            confidence = prediction * 100
        else:
            predicted_class = "NORMAL"
            confidence = (1 - prediction) * 100

        mem_end = get_process_memory_mb()
        logger.info(f"Inference completed: {predicted_class} ({confidence:.2f}%). [Current RSS: {mem_end:.2f} MB]")

        return {
            "prediction": predicted_class,
            "confidence": round(confidence, 2),
            "raw_score": round(prediction, 6)
        }


def generate_gradcam(image_path, save_path):
    # Default to False on resource-constrained environments (e.g. Render 512MB RAM) to guarantee prediction stability
    if not is_gradcam_enabled():
        logger.info("Grad-CAM generation skipped per ENABLE_GRADCAM setting.")
        return False

    with inference_lock:
        _, conv_m, grad_sub_m = get_model()
        if conv_m is None or grad_sub_m is None:
            # Lazily build sub-models only if Grad-CAM was enabled dynamically
            last_conv_layer_name = "conv5_block16_concat"
            conv_layer = model.get_layer(last_conv_layer_name)
            model_input = model.inputs[0] if isinstance(model.inputs, list) else model.input
            conv_m = tf.keras.models.Model(inputs=model_input, outputs=conv_layer.output)
            
            shape = [dim for dim in conv_layer.output.shape[1:]]
            sub_input = tf.keras.Input(shape=shape)
            x = model.get_layer('bn')(sub_input)
            x = model.get_layer('relu')(x)
            x = model.get_layer('global_average_pooling2d_1')(x)
            x = model.get_layer('dense_2')(x)
            sub_output = model.get_layer('dense_3')(x)
            grad_sub_m = tf.keras.models.Model(inputs=sub_input, outputs=sub_output)
            globals()['conv_model'] = conv_m
            globals()['grad_sub_model'] = grad_sub_m

        try:
            # 1. Load image once and preprocess for inference and blending
            with Image.open(image_path) as original_img:
                original_img = original_img.convert("RGB")
                original_size = original_img.size
                img_resized = original_img.resize((224, 224))
                
                img_array = np.array(img_resized, dtype=np.float32) / 255.0
                img_array = np.expand_dims(img_array, axis=0)

                # 2. Get conv outputs outside the GradientTape (saves massive graph-tracing memory!)
                conv_outputs = conv_m(img_array, training=False)

                # 3. Compute gradients using tape ONLY on the remaining 5 layers
                with tf.GradientTape() as tape:
                    tape.watch(conv_outputs)
                    predictions = grad_sub_m(conv_outputs, training=False)
                    class_channel = predictions[:, 0]

                # Compute gradients of output w.r.t features map activations
                grads = tape.gradient(class_channel, conv_outputs)

                # Global average pool the gradients
                pooled_grads = tf.reduce_mean(grads, axis=(0, 1, 2))

                # Weight the feature map channels
                conv_outputs_val = conv_outputs[0]
                heatmap = conv_outputs_val @ pooled_grads[..., tf.newaxis]
                heatmap = tf.squeeze(heatmap)

                # Apply ReLU to retain positive contributions and normalize
                heatmap = tf.maximum(heatmap, 0)
                max_val = tf.reduce_max(heatmap)
                if max_val == 0:
                    max_val = 1e-10
                heatmap = heatmap / max_val
                heatmap_np = heatmap.numpy()

                # 4. Convert 2D heatmap array to PIL grayscale
                heatmap_uint8 = np.uint8(255 * heatmap_np)
                heatmap_img = Image.fromarray(heatmap_uint8, mode="L")

                # Colorize using PILOps (Black -> Blue -> Red/Yellow)
                colored_heatmap = ImageOps.colorize(heatmap_img, black="black", white="red", mid="blue")

                # 5. Resize and Blend with original X-ray
                colored_heatmap = colored_heatmap.resize(original_size, Image.Resampling.LANCZOS)
                
                # Blend original 60% and heatmap 40%
                overlay_img = Image.blend(original_img, colored_heatmap, alpha=0.4)
                
                # Save output image
                overlay_img.save(save_path)

                # Explicit cleanup of temporary tensors and images
                del conv_outputs, grads, pooled_grads, heatmap, heatmap_np
                del heatmap_img, colored_heatmap, overlay_img, img_resized, img_array
                gc.collect()

                return True
        except Exception as e:
            logger.error(f"Grad-CAM generation error: {e}")
            gc.collect()
            return False