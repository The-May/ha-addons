"""Find Matter setup codes in photos, server-side (no phone camera needed).

1. QR codes are decoded with OpenCV (WeChat detector, falling back to the stock one).
2. If OCR is installed (optional: pip install rapidocr-onnxruntime) the printed 11/21-digit
   pairing code is read too. The code has a checksum, so misread digits are rejected.
"""
import re

import cv2
import numpy as np

import matter_code as mc

_wechat = _ocr = None
_ocr_checked = False


def ocr_available():
    global _ocr, _ocr_checked
    if not _ocr_checked:
        _ocr_checked = True
        try:
            from rapidocr_onnxruntime import RapidOCR
            _ocr = RapidOCR()
        except Exception:
            _ocr = None
    return _ocr is not None


def _decode(view):
    """All QR texts OpenCV can find in one image view."""
    global _wechat
    if _wechat is None and hasattr(cv2, "wechat_qrcode_WeChatQRCode"):
        _wechat = cv2.wechat_qrcode_WeChatQRCode()
    texts = []
    if _wechat is not None:
        try:
            texts += [t for t in _wechat.detectAndDecode(view)[0] if t]
        except cv2.error:
            pass
    if not texts:
        try:
            ok, dec, _, _ = cv2.QRCodeDetector().detectAndDecodeMulti(view)
            if ok:
                texts += [t for t in dec if t]
        except cv2.error:
            pass
    return texts


def _views(img):
    """Cheap attempts first; zoomed tiles last (helps small QR codes in big photos)."""
    h, w = img.shape[:2]
    m = max(h, w)
    yield img
    if m > 1800:
        s = 1800 / m
        yield cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    yield cv2.createCLAHE(2.0, (8, 8)).apply(gray)
    th, tw = int(h * 0.55), int(w * 0.55)  # 2x2 overlapping tiles, upscaled
    for y in (0, h - th):
        for x in (0, w - tw):
            tile = img[y:y + th, x:x + tw]
            f = max(1.0, 1400 / max(tile.shape[:2]))
            yield cv2.resize(tile, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC) if f > 1 else tile


def decode_qrs(img):
    found = []
    for view in _views(img):
        for t in _decode(view):
            if t not in found:
                found.append(t)
        if found:
            break
    return found


def read_pairing_codes(img):
    """OCR the photo and return checksum-valid 11/21-digit manual pairing codes."""
    if not ocr_available():
        return []
    h, w = img.shape[:2]
    if max(h, w) > 1600:
        s = 1600 / max(h, w)
        img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    result, _ = _ocr(img)
    text = " ".join(r[1] for r in (result or []))
    out = []
    for run in re.findall(r"\d(?:[\d\s\-]*\d)?", text):  # digit groups, allowing - and spaces
        digits = re.sub(r"\D", "", run)
        if len(digits) in (11, 21):
            try:
                code = mc.validate_matter_manual_code(digits)
            except Exception:
                continue
            if code not in out:
                out.append(code)
    return out


def scan_image(src):
    """-> {"unreadable": bool, "qr": [raw QR texts], "mt": [valid MT: payloads], "manual": [codes]}"""
    if isinstance(src, (bytes, bytearray)):
        import numpy as np
        img = cv2.imdecode(np.frombuffer(src, np.uint8), cv2.IMREAD_COLOR)
    else:
        img = cv2.imread(str(src))
    if img is None:
        return {"unreadable": True, "qr": [], "mt": [], "manual": [], "ocr": ocr_available()}
    qr = decode_qrs(img)
    mt = []
    for t in qr:
        if t.strip().upper().startswith("MT:"):
            try:
                if mc.parse_mt_payload(t.strip().upper()) and t.strip().upper() not in mt:
                    mt.append(t.strip().upper())
            except Exception:
                pass
    manual = [] if mt else read_pairing_codes(img)  # skip OCR when the QR already gave the code
    return {"unreadable": False, "qr": qr, "mt": mt, "manual": manual, "ocr": ocr_available()}
