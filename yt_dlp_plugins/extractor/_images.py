"""Image picking shared by the Instagram and Threads plugins.

The leading "_" makes yt-dlp's plugin loader skip this module.
"""
from yt_dlp.utils import determine_ext, parse_qs

# stp=dst-<format> names what the CDN serves; "jpegr" is an HDR JPEG.
_STP_EXTS = {'jpg': 'jpg', 'jpeg': 'jpg', 'jpegr': 'jpg', 'webp': 'webp', 'png': 'png'}


def image_ext(url):
    """Extension of the file the CDN serves for an image URL.

    The path can name the stored original instead: .heic paths served as
    JPEG with stp=dst-jpg_e35 (verified 2026-11-28). The bot takes only
    jpg/png/webp, so a .heic name dropped the photo.
    """
    for stp in parse_qs(url).get('stp') or []:
        for part in stp.split('_'):
            if part.startswith('dst-') and part[4:] in _STP_EXTS:
                return _STP_EXTS[part[4:]]
    return determine_ext(url, 'jpg')


def best_image(media, images):
    """Largest candidate in the original aspect ratio.

    Candidates come in pairs, the original and a square crop (972x1296 and
    972x972); yt-dlp's res sort would pick the crop.
    """
    def area(t):
        return (t.get('width') or 0) * (t.get('height') or 0)

    width, height = media.get('original_width'), media.get('original_height')
    if width and height:
        ratio = width / height
        original = [
            t for t in images if t.get('width') and t.get('height')
            and abs(t['width'] / t['height'] - ratio) < 0.01
        ]
        if original:
            return max(original, key=area)
    return max(images, key=area)
