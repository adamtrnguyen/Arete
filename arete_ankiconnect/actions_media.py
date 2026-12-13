"""Media storage, retrieval, listing, deletion, and note media attachment actions."""

import base64
import glob
import hashlib
import os
import re
import unicodedata
from pathlib import Path

from . import util


class MediaActions:
    """Media folder actions with path-traversal protection."""

    # Matches Anki's MediaManager._illegalCharReg without invoking deprecated stripIllegal.
    _ILLEGAL_CHAR_RE = re.compile(r'[][><:"/?*^\\|\0\r\n]')

    def _validateMediaFilename(self, filename):
        if (
            not isinstance(filename, str)
            or not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or os.path.basename(filename) != filename
        ):
            raise Exception(f"invalid media filename: {filename!r}")
        return filename

    @staticmethod
    def _isOverlyBroadRoot(root):
        if root == Path(root.anchor):
            return True
        home = Path.home().resolve()
        return home == root or home.is_relative_to(root)

    def _allowedMediaRoots(self):
        allowed_roots = [Path(self.media().dir()).resolve()]
        try:
            vault_root = util.setting("vault_root")
        except Exception:
            vault_root = None
        if vault_root:
            vault_resolved = Path(vault_root).expanduser().resolve()
            if not self._isOverlyBroadRoot(vault_resolved):
                allowed_roots.append(vault_resolved)
        return allowed_roots

    def _validateMediaSourcePath(self, path):
        if not isinstance(path, str) or not path or "\0" in path:
            raise Exception("invalid media path")
        raw = Path(path)
        if ".." in raw.parts:
            raise Exception("media path must not contain path traversal segments")
        resolved = raw.resolve()
        matched_root = next(
            (root for root in self._allowedMediaRoots() if resolved.is_relative_to(root)),
            None,
        )
        if matched_root is None:
            raise Exception("media path is outside allowed directories")
        rel = resolved.relative_to(matched_root)
        if any(part.startswith(".") for part in rel.parts):
            raise Exception("media path must not access hidden files or directories")
        if not resolved.is_file():
            raise Exception(f"media file not found: {path}")
        if resolved.stat().st_size > util.MAX_MEDIA_BYTES:
            raise Exception(f"media file exceeds {util.MAX_MEDIA_BYTES} byte limit")
        return resolved

    def addMediaFromNote(self, ankiNote, note):
        self.addMedia(ankiNote, note.get("audio"), util.MediaType.Audio)
        self.addMedia(ankiNote, note.get("video"), util.MediaType.Video)
        self.addMedia(ankiNote, note.get("picture"), util.MediaType.Picture)

    def _attachMediaItem(self, ankiNote, media, mediaType):
        try:
            mediaFilename = self.storeMediaFile(
                media["filename"],
                data=media.get("data"),
                path=media.get("path"),
                url=media.get("url"),
                skipHash=media.get("skipHash"),
                deleteExisting=media.get("deleteExisting"),
            )
            if mediaFilename is None:
                return
            if mediaType is util.MediaType.Picture:
                tag = f'<img src="{mediaFilename}">'
            elif mediaType in (util.MediaType.Audio, util.MediaType.Video):
                tag = f"[sound:{mediaFilename}]"
            else:
                return
            for field in media["fields"]:
                if field in ankiNote:
                    ankiNote[field] += tag
        except Exception as e:
            errorMessage = str(e).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            for field in media["fields"]:
                if field in ankiNote:
                    ankiNote[field] += errorMessage

    def addMedia(self, ankiNote, mediaObjectOrList, mediaType):
        if mediaObjectOrList is None:
            return

        mediaList = (
            mediaObjectOrList if isinstance(mediaObjectOrList, list) else [mediaObjectOrList]
        )

        for media in mediaList:
            if media is not None and len(media["fields"]) > 0:
                self._attachMediaItem(ankiNote, media, mediaType)

    def _readMediaPayload(self, data, path, url):
        if data:
            if not isinstance(data, str) or len(data) > (util.MAX_MEDIA_BYTES * 4 // 3) + 8:
                raise Exception(f"media data exceeds {util.MAX_MEDIA_BYTES} byte limit")
            mediaData = base64.b64decode(data)
            if len(mediaData) > util.MAX_MEDIA_BYTES:
                raise Exception(f"media data exceeds {util.MAX_MEDIA_BYTES} byte limit")
            return mediaData
        if path:
            resolved = self._validateMediaSourcePath(path)
            with open(resolved, "rb") as f:
                mediaData = f.read(util.MAX_MEDIA_BYTES + 1)
            if len(mediaData) > util.MAX_MEDIA_BYTES:
                raise Exception(f"media file exceeds {util.MAX_MEDIA_BYTES} byte limit")
            return mediaData
        return util.download(url)

    @util.api()
    def storeMediaFile(
        self, filename, data=None, path=None, url=None, skipHash=None, deleteExisting=True
    ):
        if not (data or path or url):
            raise Exception('You must provide a "data", "path", or "url" field.')
        safe_filename = self._validateMediaFilename(filename)
        mediaData = self._readMediaPayload(data, path, url)

        if skipHash is None:
            skip = False
        else:
            m = hashlib.md5(usedforsecurity=False)
            m.update(mediaData)
            skip = skipHash == m.hexdigest()

        if skip:
            return None
        if deleteExisting:
            self.deleteMediaFile(safe_filename)
        return self.media().write_data(safe_filename, mediaData)

    @util.api()
    def retrieveMediaFile(self, filename):
        if not isinstance(filename, str):
            return False
        filename = os.path.basename(filename)
        filename = unicodedata.normalize("NFC", filename)
        filename = self._ILLEGAL_CHAR_RE.sub("", filename)
        if filename in {"", ".", ".."}:
            return False

        media_dir = Path(self.media().dir()).resolve()
        path = (media_dir / filename).resolve()
        if not path.is_relative_to(media_dir) or not path.is_file():
            return False
        if path.stat().st_size > util.MAX_MEDIA_BYTES:
            raise Exception(f"media file exceeds {util.MAX_MEDIA_BYTES} byte limit")

        with open(path, "rb") as file:
            return base64.b64encode(file.read()).decode("ascii")

    @util.api()
    def getMediaFilesNames(self, pattern="*"):
        if (
            not isinstance(pattern, str)
            or pattern in {"", ".", ".."}
            or os.path.isabs(pattern)
            or "/" in pattern
            or "\\" in pattern
        ):
            raise Exception(f"invalid media pattern: {pattern!r}")
        media_dir = Path(self.media().dir()).resolve()
        return [
            name
            for name in glob.glob(pattern, root_dir=media_dir)
            if (media_dir / name).resolve().is_relative_to(media_dir)
        ]

    @util.api()
    def deleteMediaFile(self, filename):
        safe_filename = self._validateMediaFilename(filename)
        self.media().trash_files([safe_filename])

    @util.api()
    def getMediaDirPath(self):
        return os.path.abspath(self.media().dir())
