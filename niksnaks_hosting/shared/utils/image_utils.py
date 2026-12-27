from __future__ import annotations

import io

from PIL import Image

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk
except Exception:
    # Not only ImportError. require_version raises ValueError when the typelib is missing, and
    # a half-installed PyGObject leaves an empty `gi` that can be imported. The picture
    # functions below only need PIL, and the web panel uses them without GTK.
    gi = None
    GdkPixbuf = None
    Gdk = None
    GLib = None
    Gtk = None

def convert_to_png(input_path: str, output_path: str, size: int = 128, crop_box: tuple = None) -> str:
    img = Image.open(input_path)
    img = img.convert("RGBA")

    if crop_box:
        x, y, w, h = crop_box
        img = img.crop((x, y, x + w, y + h))
    else:

        w, h = img.size
        min_dim = min(w, h)
        left = (w - min_dim) // 2
        top = (h - min_dim) // 2
        img = img.crop((left, top, left + min_dim, top + min_dim))

    img = img.resize((size, size), Image.Resampling.LANCZOS)
    img.save(output_path, "PNG")
    return output_path

def png_bytes(source_path: str, size: int = 128) -> bytes:
    """*source_path* as a square PNG of *size*, in bytes.

    Bytes and not a file, because PIL can only write to this computer's disk and the server's
    folder may be on another one.
    """
    img = Image.open(source_path).convert("RGBA")
    width, height = img.size
    side = min(width, height)
    img = img.crop(
        ((width - side) // 2, (height - side) // 2, (width - side) // 2 + side, (height - side) // 2 + side)
    )
    img = img.resize((size, size), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def write_minecraft_server_icon(source_icon_path: str, server_dir, size: int = 64) -> str | None:
    """Write the picture that Minecraft shows in the multiplayer list.

    server_dir is the folder object, a Path here and a RemotePath on a host. Do not rebuild it
    as a Path, because a remote folder would then be a path on this computer.
    """
    try:
        server_dir.mkdir(parents=True, exist_ok=True)
        out = server_dir / "server-icon.png"
        out.write_bytes(png_bytes(source_icon_path, size))
        return str(out)
    except Exception:
        return None


def load_texture(data: bytes):
    """A paintable from PNG bytes, for a picture that is not on this computer's disk."""
    if not data or Gdk is None:
        return None
    try:
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
    except Exception:
        return None

def load_pixbuf(path: str, size: int = 128) -> GdkPixbuf.Pixbuf | None:
    if GdkPixbuf is None:
        return None
    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)
        return pixbuf
    except Exception:
        return None

