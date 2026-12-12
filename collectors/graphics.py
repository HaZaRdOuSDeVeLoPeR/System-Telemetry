"""Isolated graphics API and video capability inventory."""
from __future__ import annotations

import ctypes
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from core.models import Metric
from core.registry import register

try:
    import pynvml  # type: ignore[import-not-found]
except ImportError:
    pynvml = None


def metric(value: Any, unit: str, source: str) -> Metric:
    return Metric(value, unit, source)


def _optional_command(args: list[str], timeout_ms: int) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(
            args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=max(timeout_ms, 50) / 1000.0, check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"{args[0]} timed out after {timeout_ms} ms"
    except OSError as exc:
        return None, f"{args[0]}: {exc}"
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        return None, f"{args[0]} exited {proc.returncode}: {output[-1000:]}"
    return output, None


def _normalize_pci_bus_id(value: Any) -> str | None:
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.split("\x00", 1)[0].strip().lower()
    match = re.fullmatch(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", value)
    if match:
        return f"{int(match.group(1), 16):04x}:{match.group(2)}:{match.group(3)}.{match.group(4)}"
    return value


def _target_gpu_pci(settings: dict[str, Any]) -> str | None:
    """Resolve the selected NVIDIA device BDF for EGL device matching."""
    configured = settings.get("gpu_pci_bus_id")
    if configured is not None:
        return _normalize_pci_bus_id(configured)
    if pynvml is None:
        return None
    initialized = False
    try:
        pynvml.nvmlInit()
        initialized = True
        handle = pynvml.nvmlDeviceGetHandleByIndex(int(settings.get("gpu_index", 0)))
        info = pynvml.nvmlDeviceGetPciInfo(handle)
        bus_id = getattr(info, "busId", None)
        return _normalize_pci_bus_id(bus_id)
    except Exception:
        return None
    finally:
        if initialized:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass


def _version_string(value):
    return f"{(value >> 22) & 0x7f}.{(value >> 12) & 0x3ff}.{value & 0xfff}"


class _VkApplicationInfo(ctypes.Structure):
    _fields_ = [
        ("sType", ctypes.c_uint32), ("pNext", ctypes.c_void_p),
        ("pApplicationName", ctypes.c_char_p), ("applicationVersion", ctypes.c_uint32),
        ("pEngineName", ctypes.c_char_p), ("engineVersion", ctypes.c_uint32),
        ("apiVersion", ctypes.c_uint32),
    ]


class _VkInstanceCreateInfo(ctypes.Structure):
    _fields_ = [
        ("sType", ctypes.c_uint32), ("pNext", ctypes.c_void_p),
        ("flags", ctypes.c_uint32), ("pApplicationInfo", ctypes.POINTER(_VkApplicationInfo)),
        ("enabledLayerCount", ctypes.c_uint32), ("ppEnabledLayerNames", ctypes.c_void_p),
        ("enabledExtensionCount", ctypes.c_uint32), ("ppEnabledExtensionNames", ctypes.c_void_p),
    ]


class _VkPhysicalDeviceProperties(ctypes.Structure):
    # The initial fields are the Vulkan ABI-defined prefix; trailing storage
    # safely accommodates the implementation-specific limits/sparse properties.
    _fields_ = [
        ("apiVersion", ctypes.c_uint32), ("driverVersion", ctypes.c_uint32),
        ("vendorID", ctypes.c_uint32), ("deviceID", ctypes.c_uint32),
        ("deviceType", ctypes.c_uint32), ("deviceName", ctypes.c_char * 256),
        ("pipelineCacheUUID", ctypes.c_ubyte * 16), ("_tail", ctypes.c_ubyte * 1024),
    ]


def _vulkan_version():
    vk = None
    instance = ctypes.c_void_p()
    loader_version = None
    try:
        vk = ctypes.CDLL("libvulkan.so.1")
        get_version = vk.vkEnumerateInstanceVersion
        get_version.restype = ctypes.c_int32
        get_version.argtypes = [ctypes.POINTER(ctypes.c_uint32)]
        raw_version = ctypes.c_uint32(0)
        result = get_version(ctypes.byref(raw_version))
        if result != 0:
            raise RuntimeError(f"vkEnumerateInstanceVersion returned {result}")
        loader_version = _version_string(raw_version.value)

        app = _VkApplicationInfo(0, None, b"system-telemetry", 1, b"system-telemetry", 1, raw_version.value)
        create = _VkInstanceCreateInfo(1, None, 0, ctypes.pointer(app), 0, None, 0, None)
        create_instance = vk.vkCreateInstance
        create_instance.restype = ctypes.c_int32
        create_instance.argtypes = [ctypes.POINTER(_VkInstanceCreateInfo), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        result = create_instance(ctypes.byref(create), None, ctypes.byref(instance))
        if result != 0:
            return {
                "available": True, "loader_version": loader_version, "devices": [],
                "device_enumeration_error": f"vkCreateInstance returned {result}",
            }

        enumerate_devices = vk.vkEnumeratePhysicalDevices
        enumerate_devices.restype = ctypes.c_int32
        enumerate_devices.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p)]
        count = ctypes.c_uint32(0)
        result = enumerate_devices(instance, ctypes.byref(count), None)
        if result != 0:
            return {
                "available": True, "loader_version": loader_version, "devices": [],
                "device_enumeration_error": f"vkEnumeratePhysicalDevices count returned {result}",
            }
        handles = (ctypes.c_void_p * count.value)()
        if count.value:
            result = enumerate_devices(instance, ctypes.byref(count), handles)
            if result != 0:
                return {
                    "available": True, "loader_version": loader_version, "devices": [],
                    "device_enumeration_error": f"vkEnumeratePhysicalDevices returned {result}",
                }

        get_properties = vk.vkGetPhysicalDeviceProperties
        get_properties.restype = None
        get_properties.argtypes = [ctypes.c_void_p, ctypes.POINTER(_VkPhysicalDeviceProperties)]
        devices = []
        type_names = {1: "integrated", 2: "discrete", 3: "virtual", 4: "cpu", 0: "other"}
        for handle in handles:
            props = _VkPhysicalDeviceProperties()
            get_properties(handle, ctypes.byref(props))
            devices.append({
                "name": bytes(props.deviceName).split(b"\0", 1)[0].decode("utf-8", "replace"),
                "vendor_id": f"0x{props.vendorID:04x}",
                "device_id": f"0x{props.deviceID:04x}",
                "device_type": type_names.get(props.deviceType, f"unknown:{props.deviceType}"),
                "api_version": _version_string(props.apiVersion),
                "driver_version": props.driverVersion,
            })
        return {"available": True, "loader_version": loader_version, "devices": devices}
    except Exception as exc:
        return {"available": False, "loader_version": loader_version, "devices": [], "error": str(exc)}
    finally:
        if vk is not None and instance:
            try:
                destroy = vk.vkDestroyInstance
                destroy.restype = None
                destroy.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                destroy(instance, None)
            except Exception:
                pass


def _drm_pci_address(device_path):
    if not device_path:
        return None
    try:
        resolved = (Path("/sys/class/drm") / Path(device_path).name / "device").resolve()
        # The resolved device directory is normally .../0000:BB:DD.F.
        candidate = resolved.name.lower()
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", candidate):
            return candidate
    except OSError:
        pass
    return None


def _opengl_version(target_pci=None):
    """Query a headless OpenGL context using the known-working EGL sequence.

    Device metadata is deliberately queried only after context creation: the
    standalone probe succeeds without pre-querying EGL device strings, and some
    vendor EGL implementations are sensitive to the order of those calls.
    """
    egl = None
    try:
        egl = ctypes.CDLL("libEGL.so.1")
        gl = ctypes.CDLL("libOpenGL.so.0")
        EGL_OPENGL_API, EGL_NONE = 0x30A2, 0x3038
        EGL_PLATFORM_DEVICE_EXT = 0x313F
        EGL_NO_CONTEXT, EGL_NO_SURFACE = ctypes.c_void_p(0), ctypes.c_void_p(0)
        EGL_DRM_DEVICE_FILE_EXT = 0x3233

        egl.eglGetProcAddress.restype = ctypes.c_void_p
        egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]
        egl.eglGetPlatformDisplay.restype = ctypes.c_void_p
        egl.eglGetPlatformDisplay.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        egl.eglInitialize.restype = ctypes.c_uint
        egl.eglInitialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        egl.eglBindAPI.restype = ctypes.c_uint
        egl.eglBindAPI.argtypes = [ctypes.c_uint]
        egl.eglChooseConfig.restype = ctypes.c_uint
        egl.eglChooseConfig.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        egl.eglCreateContext.restype = ctypes.c_void_p
        egl.eglCreateContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        egl.eglMakeCurrent.restype = ctypes.c_uint
        egl.eglMakeCurrent.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        egl.eglDestroyContext.restype = ctypes.c_uint
        egl.eglDestroyContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        egl.eglTerminate.restype = ctypes.c_uint
        egl.eglTerminate.argtypes = [ctypes.c_void_p]
        egl.eglGetError.restype = ctypes.c_uint
        egl.eglGetError.argtypes = []

        query_devices_ptr = egl.eglGetProcAddress(b"eglQueryDevicesEXT")
        query_string_ptr = egl.eglGetProcAddress(b"eglQueryDeviceStringEXT")
        if not query_devices_ptr:
            raise RuntimeError("eglQueryDevicesEXT is unavailable")
        query_devices = ctypes.CFUNCTYPE(
            ctypes.c_uint, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int),
        )(query_devices_ptr)
        query_string = (
            ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int)(query_string_ptr)
            if query_string_ptr else None
        )
        devices = (ctypes.c_void_p * 4)()
        count = ctypes.c_int(0)
        if not query_devices(4, devices, ctypes.byref(count)) or count.value == 0:
            raise RuntimeError("no EGL devices found")

        errors = []
        fallback_result = None
        for index, device in enumerate(devices[:count.value]):
            display = ctypes.c_void_p(egl.eglGetPlatformDisplay(EGL_PLATFORM_DEVICE_EXT, device, None))
            if not display or not egl.eglInitialize(display, None, None):
                errors.append(f"EGL device {index}: initialization failed (0x{egl.eglGetError():x})")
                continue
            context = ctypes.c_void_p()
            try:
                if not egl.eglBindAPI(EGL_OPENGL_API):
                    errors.append(f"EGL device {index}: eglBindAPI failed (0x{egl.eglGetError():x})")
                    continue
                attrs = (ctypes.c_int * 3)(0x3040, 0x0008, EGL_NONE)
                config = ctypes.c_void_p()
                config_count = ctypes.c_int(0)
                # Match the successful standalone probe: attempt context creation
                # even if EGL's config count/boolean result is unexpectedly zero.
                egl.eglChooseConfig(display, attrs, ctypes.byref(config), 1, ctypes.byref(config_count))
                context = ctypes.c_void_p(egl.eglCreateContext(display, config, EGL_NO_CONTEXT, None))
                if not context:
                    errors.append(
                        f"EGL device {index}: context creation failed "
                        f"(configs={config_count.value}, error=0x{egl.eglGetError():x})"
                    )
                    continue
                if not egl.eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, context):
                    errors.append(f"EGL device {index}: eglMakeCurrent failed (0x{egl.eglGetError():x})")
                    continue

                gl.glGetString.restype = ctypes.c_char_p
                gl.glGetString.argtypes = [ctypes.c_uint]
                version = gl.glGetString(0x1F02)
                vendor = gl.glGetString(0x1F00)
                renderer = gl.glGetString(0x1F01)
                if not version:
                    errors.append(f"EGL device {index}: glGetString(GL_VERSION) returned NULL")
                    continue

                drm_path = None
                if query_string:
                    raw_path = query_string(device, EGL_DRM_DEVICE_FILE_EXT)
                    drm_path = raw_path.decode("utf-8", "replace") if raw_path else None
                pci = _drm_pci_address(drm_path)
                result = {
                    "available": True,
                    "version": version.decode("utf-8", "replace"),
                    "vendor": vendor.decode("utf-8", "replace") if vendor else None,
                    "renderer": renderer.decode("utf-8", "replace") if renderer else None,
                    "egl_device_index": index,
                    "drm_device": drm_path,
                    "pci_address": pci,
                    "matches_target_gpu": bool(target_pci and pci == target_pci.lower()),
                    "device_count": count.value,
                }
                if not target_pci or result["matches_target_gpu"]:
                    return result
                if fallback_result is None:
                    fallback_result = result
            finally:
                if context:
                    try:
                        egl.eglMakeCurrent(display, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT)
                    except Exception:
                        pass
                    try:
                        egl.eglDestroyContext(display, context)
                    except Exception:
                        pass
                egl.eglTerminate(display)
        if fallback_result is not None:
            return fallback_result
        raise RuntimeError("; ".join(errors) if errors else "no EGL device produced an OpenGL context")
    except Exception as exc:
        return {"available": False, "version": None, "error": str(exc)}


def _cl_string(cl, device, param):
    size = ctypes.c_size_t(0)
    status = cl.clGetDeviceInfo(device, param, 0, None, ctypes.byref(size))
    if status != 0 or size.value == 0:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    status = cl.clGetDeviceInfo(device, param, size.value, buffer, None)
    return buffer.value.decode("utf-8", "replace").strip() if status == 0 else None


def _opencl_versions():
    try:
        cl = ctypes.CDLL("libOpenCL.so.1")
        cl.clGetPlatformIDs.restype = ctypes.c_int
        cl.clGetPlatformIDs.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        cl.clGetPlatformInfo.restype = ctypes.c_int
        cl.clGetPlatformInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        cl.clGetDeviceIDs.restype = ctypes.c_int
        cl.clGetDeviceIDs.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        cl.clGetDeviceInfo.restype = ctypes.c_int
        cl.clGetDeviceInfo.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]

        count = ctypes.c_uint(0)
        status = cl.clGetPlatformIDs(0, None, ctypes.byref(count))
        if status != 0:
            raise RuntimeError(f"clGetPlatformIDs returned {status}")
        if count.value == 0:
            return {"available": False, "platforms": [], "error": "no OpenCL platforms found"}
        platforms = (ctypes.c_void_p * count.value)()
        status = cl.clGetPlatformIDs(count.value, platforms, None)
        if status != 0:
            raise RuntimeError(f"clGetPlatformIDs enumeration returned {status}")

        values = []
        for index, platform in enumerate(platforms):
            size = ctypes.c_size_t(0)
            status = cl.clGetPlatformInfo(platform, 0x0901, 0, None, ctypes.byref(size))
            version = None
            if status == 0 and size.value:
                buffer = ctypes.create_string_buffer(size.value)
                status = cl.clGetPlatformInfo(platform, 0x0901, size.value, buffer, None)
                version = buffer.value.decode("utf-8", "replace").strip() if status == 0 else None
            platform_name = None
            size = ctypes.c_size_t(0)
            if cl.clGetPlatformInfo(platform, 0x0902, 0, None, ctypes.byref(size)) == 0 and size.value:
                buffer = ctypes.create_string_buffer(size.value)
                if cl.clGetPlatformInfo(platform, 0x0902, size.value, buffer, None) == 0:
                    platform_name = buffer.value.decode("utf-8", "replace").strip()

            device_count = ctypes.c_uint(0)
            device_status = cl.clGetDeviceIDs(platform, 0xFFFFFFFFFFFFFFFF, 0, None, ctypes.byref(device_count))
            devices = []
            if device_status == 0 and device_count.value:
                handles = (ctypes.c_void_p * device_count.value)()
                device_status = cl.clGetDeviceIDs(platform, 0xFFFFFFFFFFFFFFFF, device_count.value, handles, None)
                if device_status == 0:
                    for device in handles:
                        dtype = ctypes.c_uint64(0)
                        cl.clGetDeviceInfo(device, 0x1000, ctypes.sizeof(dtype), ctypes.byref(dtype), None)
                        mem = ctypes.c_uint64(0)
                        cl.clGetDeviceInfo(device, 0x101F, ctypes.sizeof(mem), ctypes.byref(mem), None)
                        type_names = [name for bit, name in ((1, "default"), (2, "cpu"), (4, "gpu"), (8, "accelerator")) if dtype.value & bit]
                        devices.append({
                            "name": _cl_string(cl, device, 0x102B),
                            "vendor": _cl_string(cl, device, 0x102C),
                            "version": _cl_string(cl, device, 0x102F),
                            "type": type_names or ["unknown"],
                            "global_memory_mib": round(mem.value / 1048576, 2),
                        })
            values.append({
                "index": index, "name": platform_name, "version": version,
                "devices": devices,
                "error": None if device_status in (0, -1) else f"clGetDeviceIDs returned {device_status}",
            })
        return {"available": True, "platforms": values}
    except OSError as exc:
        return {"available": False, "platforms": [], "error": str(exc)}
    except Exception as exc:
        return {"available": False, "platforms": [], "error": str(exc)}


def _parse_vaapi(text):
    driver_match = re.search(r"Driver version:\s*(.+)", text)
    profiles = []
    for line in text.splitlines():
        match = re.search(r"VAProfile([A-Za-z0-9_]+)\s*:\s*VAEntrypoint([A-Za-z0-9_]+)", line)
        if match:
            profiles.append({"profile": match.group(1), "entrypoint": match.group(2)})
    return {"available": True, "driver": driver_match.group(1).strip() if driver_match else None, "profiles": profiles}


def _parse_ffmpeg_list(text):
    codecs = []
    pattern = re.compile(r"^\s*([VAS\.][F\.][S\.][X\.][B\.][D\.])\s+(\S+)(?:\s|$)")
    for line in text.splitlines():
        match = pattern.match(line)
        if match and match.group(2) != "=":
            codecs.append(match.group(2))
    return codecs


def _video_capabilities(settings):
    timeout = max(250, int(settings.get("timeout_ms", 12000)) // 3)
    device = settings.get("vaapi_device", "/dev/dri/renderD128")
    try:
        proc = subprocess.run(["vainfo", "--display", "drm", "--device", device], capture_output=True,
                              text=True, timeout=timeout / 1000, check=False)
        if proc.returncode == 0:
            vaapi = _parse_vaapi((proc.stdout + "\n" + proc.stderr).strip())
        else:
            vaapi = {"available": False, "driver": None, "profiles": [],
                     "error": f"vainfo exited {proc.returncode}: {proc.stderr.strip()}"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        vaapi = {"available": False, "driver": None, "profiles": [], "error": str(exc)}
    enc, enc_error = _optional_command(["ffmpeg", "-hide_banner", "-encoders"], timeout)
    dec, dec_error = _optional_command(["ffmpeg", "-hide_banner", "-decoders"], timeout)
    ffmpeg = {"available": enc is not None, "encoders": _parse_ffmpeg_list(enc or ""),
              "decoders_available": dec is not None, "decoders": _parse_ffmpeg_list(dec or ""),
              "capability_scope": "compiled_in"}
    if enc_error:
        ffmpeg["error"] = enc_error
    if dec_error:
        ffmpeg["decoders_error"] = dec_error
    return {"graphics.video.vaapi": metric(vaapi, "json", "vainfo"), "graphics.video.ffmpeg": metric(ffmpeg, "json", "ffmpeg")}


@register("graphics.collect_metric")
def collect_graphics(settings: dict[str, Any]) -> dict[str, Metric]:
    timings = {}
    started = time.perf_counter()

    target_pci = _target_gpu_pci(settings)

    t = time.perf_counter()
    vulkan = _vulkan_version()
    timings["vulkan_ms"] = round((time.perf_counter() - t) * 1000, 3)

    t = time.perf_counter()
    opengl = _opengl_version(target_pci)
    timings["opengl_ms"] = round((time.perf_counter() - t) * 1000, 3)

    t = time.perf_counter()
    opencl = _opencl_versions()
    timings["opencl_ms"] = round((time.perf_counter() - t) * 1000, 3)

    t = time.perf_counter()
    video = _video_capabilities(settings)
    timings["video_ms"] = round((time.perf_counter() - t) * 1000, 3)

    values = {
        "graphics.vulkan": metric(vulkan, "json", "vulkan"),
        "graphics.opengl": metric(opengl, "json", "egl+opengl"),
        "graphics.opencl": metric(opencl, "json", "opencl"),
    }
    values.update(video)
    timings["total_ms"] = round((time.perf_counter() - started) * 1000, 3)
    values["graphics.collection_timings_ms"] = metric(timings, "json", "collector")
    return values
