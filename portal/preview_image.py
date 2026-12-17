"""One disposable preview from a verified VMOS turn or reward screen."""

MAX_PREVIEW_BYTES = 96 * 1024


def encode_preview(image, phase):
    """Recheck the pixels in the background. Never substitute an unredacted frame."""
    # The web process only imports the size limit.
    import cv2 as cv
    import numpy as np

    from drapo.adb_runtime import SUPPORTED_SIZES
    from drapo.vision import Reader
    from .menus import normalize
    from .transfer_screen import rectangles
    from .vmos_panels import BUTTONS, seen

    if (type(phase) is not str or phase not in ("battle", "results")
            or not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.shape[2:] != (3,) or image.shape[:2][::-1] not in SUPPORTED_SIZES):
        return None

    try:
        view = normalize(image)
        # Refuse input fields and login panels even if a hand is visible underneath.
        if rectangles(view) or any(seen(view, panel) for panel in BUTTONS):
            return None
        if phase == "battle":
            # Use an independent reader so the stream's live turn state is untouched.
            if Reader().read(image) is None:
                return None
        elif not seen(view, "results"):
            return None

        # Exclude the Android status and heads-up area, character HUD and navigation
        # bar before resizing for the browser. No source file or metadata is copied.
        crop = cv.resize(view[312:1152], (360, 560), interpolation=cv.INTER_AREA)
        for quality in (72, 55):
            ok, data = cv.imencode(".jpg", crop, [cv.IMWRITE_JPEG_QUALITY, quality])
            if ok and 0 < data.nbytes <= MAX_PREVIEW_BYTES:
                return data.tobytes()
    except (cv.error, OSError, ValueError):
        return None
    return None
