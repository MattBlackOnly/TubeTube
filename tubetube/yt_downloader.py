import re
import os
import queue
import logging
import platform
import threading
import random
import yt_dlp
from settings import DownloadCancelledException
import helpers


class PlaylistConfig:

    FOLDER_PER_ALBUM_ENV = "FOLDER_PER_ALBUM"
    FOLDER_PER_ALBUM_DEFAULT = "False"

    MAX_DEPTH = 8
    PLAYLIST_IE_KEYS = ("YoutubeTab", "YoutubePlaylist")
    PLAYLIST_URL_MARKER = "youtube.com/playlist?list="

    FOLDER_SEPARATOR = "/"
    INVALID_FOLDER_CHARS = r'[<>:"/\\|?*]'
    DEFAULT_TITLE = "Playlist"

    TOPIC_FILENAME_FORMAT_ENV = "TOPIC_FILENAME_FORMAT"
    TOPIC_FILENAME_FORMAT_DEFAULT = "{artist} - {title}"
    TOPIC_ARTIST_PATTERN = re.compile(r"^(?P<artist>.+?)\s+-\s+(?:Topic|Releases)\b")
    TRACK_NUMBER_PAD = 2

    EXCLUDED_RELEASE_KEYWORDS_ENV = "EXCLUDED_RELEASE_KEYWORDS"
    EXCLUDED_RELEASE_KEYWORDS_DEFAULT = "live,unplugged,concert,acoustic,demo"

    VERSION_WORDS = re.compile(
        r"\b(?:mix|remix|edit|version|dub|instrumental|a cappella|acapella|sped up|slowed|reverb|vip|remaster(?:ed)?|clean|explicit)\b",
        re.IGNORECASE,
    )
    VERSION_GROUP = re.compile(r"[\(\[][^\)\]]*[\)\]]|\s[-\u2013\u2014]\s.*$")

    CHANNEL_ROOT_PATTERN = re.compile(
        r"^(https?://(?:(?:www|m|music)\.)?youtube\.com/"
        r"(?:channel/UC[\w-]{22}|@[\w.\-]+))"
        r"(?:/(?:videos|releases|featured|shorts|streams|playlists))?/?(?:\?.*)?$"
    )
    CHANNEL_TABS = ("releases",)
    CHANNEL_ID_PATTERN = re.compile(r"/channel/(UC[\w-]{22})")

    EMPTY_TOAST_TITLE = "Nothing found to download"
    EMPTY_TOAST_BODY = "No videos or releases were found at {url}."

    @staticmethod
    def is_excluded_release(title):
        keywords = os.getenv(
            PlaylistConfig.EXCLUDED_RELEASE_KEYWORDS_ENV,
            PlaylistConfig.EXCLUDED_RELEASE_KEYWORDS_DEFAULT,
        )
        if not keywords.strip():
            return False

        normalised_title = re.sub(r"[^a-z0-9]+", " ", str(title or "").casefold()).strip()
        if not normalised_title:
            return False

        padded_title = f" {normalised_title} "
        for keyword in keywords.split(","):
            normalised_keyword = re.sub(r"[^a-z0-9]+", " ", keyword.casefold()).strip()
            if normalised_keyword and f" {normalised_keyword} " in padded_title:
                return True

        return False

    @staticmethod
    def split_version(title):
        """'Song (Extended Mix)' -> ('song', '(Extended Mix)'): the song's base name and its version text."""
        versions = []

        def take(match):
            text = match.group(0)
            if PlaylistConfig.VERSION_WORDS.search(text) or PlaylistConfig.is_excluded_release(text):
                versions.append(text)
                return " "
            return text

        base = PlaylistConfig.VERSION_GROUP.sub(take, str(title or ""))
        base = re.sub(r"[^a-z0-9]+", " ", base.casefold()).strip()
        return base, " ".join(versions)


class PlaylistResolver:
    def __init__(self, ydl, folder_per_album=False, filename_format=PlaylistConfig.TOPIC_FILENAME_FORMAT_DEFAULT):
        self.ydl = ydl
        self.folder_per_album = folder_per_album
        self.filename_format = filename_format
        try:
            self.filename_format.format(track="01", artist="artist", title="title")
        except (KeyError, IndexError, ValueError) as e:
            logging.error(f"Invalid {PlaylistConfig.TOPIC_FILENAME_FORMAT_ENV} '{filename_format}' ({e}). Using the default.")
            self.filename_format = PlaylistConfig.TOPIC_FILENAME_FORMAT_DEFAULT

    @staticmethod
    def fallback_urls(url):
        match = PlaylistConfig.CHANNEL_ROOT_PATTERN.match(url or "")
        if not match:
            return []

        base_url = match.group(1)
        base_url = base_url.replace("music.youtube.com", "www.youtube.com")
        return [f"{base_url}/releases"]

    @staticmethod
    def is_playlist_link(entry):
        if entry.get("_type") == "playlist":
            return True
        if entry.get("ie_key") in PlaylistConfig.PLAYLIST_IE_KEYS:
            return True
        return PlaylistConfig.PLAYLIST_URL_MARKER in (entry.get("url") or "")

    @staticmethod
    def folder_name(info):
        title = info.get("title") or info.get("id") or PlaylistConfig.DEFAULT_TITLE
        topic_match = PlaylistConfig.TOPIC_ARTIST_PATTERN.match(str(title))
        if topic_match:
            title = topic_match.group("artist")
        return re.sub(PlaylistConfig.INVALID_FOLDER_CHARS, "-", str(title)).strip() or PlaylistConfig.DEFAULT_TITLE

    @staticmethod
    def artist(info):
        match = PlaylistConfig.TOPIC_ARTIST_PATTERN.match(info.get("title") or "")
        return match.group("artist") if match else None

    def filename(self, entry, artist, track):
        title = entry.get("title")
        if not artist or not title:
            return None
        return self.filename_format.format(track=str(track).zfill(PlaylistConfig.TRACK_NUMBER_PAD), artist=artist, title=title)

    @staticmethod
    def _entry_url(entry):
        url = entry.get("webpage_url") or entry.get("url")
        if url and isinstance(url, str) and url.startswith(("http://", "https://")):
            return url

        identifier = url or entry.get("id")
        if not identifier:
            return None

        if PlaylistResolver.is_playlist_link(entry):
            return f"https://www.youtube.com/playlist?list={identifier}"
        return f"https://www.youtube.com/watch?v={identifier}"

    def resolve(self, info, flatten_folders=False, unique_songs=False, progress=None):
        artist = self.artist(info)
        seen = set()
        items = []
        for entry, folders, track in self._walk(info, [], progress=progress):
            video_id = entry.get("id")
            entry_url = self._entry_url(entry)
            key = video_id or entry_url
            if not entry_url or (key and key in seen):
                continue
            if key:
                seen.add(key)
            resolved_entry = dict(entry)
            resolved_entry["webpage_url"] = entry_url
            items.append((resolved_entry, folders, track))

        if unique_songs:
            items = self._one_version_per_song(items)

        for resolved_entry, folders, track in items:
            keep_album_folders = self.folder_per_album and not flatten_folders
            yield resolved_entry, (folders if keep_album_folders else folders[:1]), self.filename(resolved_entry, artist, track)

    @staticmethod
    def _one_version_per_song(items):
        """Keep one entry per song: the first normal version, or the first live/demo/etc. one if no normal version exists."""
        chosen = {}
        for index, (entry, folders, _track) in enumerate(items):
            base, version = PlaylistConfig.split_version(entry.get("title"))
            excluded = PlaylistConfig.is_excluded_release(version) or any(
                PlaylistConfig.is_excluded_release(folder) for folder in folders[1:]
            )
            key = base or entry.get("id") or index
            if key not in chosen or (chosen[key][1] and not excluded):
                chosen[key] = (index, excluded)

        keep = {index for index, _ in chosen.values()}
        for index, (entry, _folders, _track) in enumerate(items):
            if index not in keep:
                logging.info(f"Skipping alternate version: {entry.get('title')}")
        return [item for index, item in enumerate(items) if index in keep]

    def _walk(self, info, parents, depth=0, progress=None):
        if not info or depth > PlaylistConfig.MAX_DEPTH:
            return

        folders = parents + [self.folder_name(info)]
        entries = info.get("entries") or []

        for track, entry in enumerate(entries, start=1):
            if not entry:
                continue

            if entry.get("entries") is not None:
                yield from self._walk(entry, folders, depth + 1, progress)
                continue

            if self.is_playlist_link(entry):
                link = self._entry_url(entry)
                if not link or depth >= PlaylistConfig.MAX_DEPTH:
                    continue
                if progress and depth == 0:
                    progress(track, len(entries), entry.get("title"))
                try:
                    sub_info = self.ydl.extract_info(link, download=False)
                except Exception as e:
                    logging.warning(f"Error expanding playlist {link}: {e}")
                    continue
                if sub_info and sub_info.get("entries") is not None:
                    if not sub_info.get("title") and entry.get("title"):
                        sub_info["title"] = entry["title"]
                    yield from self._walk(sub_info, folders, depth + 1, progress)
                elif sub_info:
                    yield sub_info, folders, track
                continue

            yield entry, folders, track


class DownloadManager:
    def __init__(self):
        self.download_queue = queue.Queue()
        self.all_items = {}
        self.lock = threading.Lock()
        self.stop_signals = {}

        os_system = platform.system()
        logging.info(f"OS: {os_system}")

        self.ffmpeg_location = "D:\\" if os_system == "Windows" else "/usr/bin/ffmpeg"
        logging.info(f"FFmpeg location set to: {self.ffmpeg_location}")

        self.verbose_ytdlp = bool(os.getenv("VERBOSE_LOGS", "False").lower() == "true")
        logging.info(f"Verbose logging for yt-dlp set to: {self.verbose_ytdlp}")

        self.trim_metadata = bool(os.getenv("TRIM_METADATA", "False").lower() == "true")
        logging.info(f"Trim Metadata set to: {self.trim_metadata}")

        self.preferred_language = os.getenv("PREFERRED_LANGUAGE", "en")
        logging.info(f"Preferred Audio Language: {self.preferred_language}")

        self.preferred_audio_codec = os.getenv("PREFERRED_AUDIO_CODEC", "aac")
        logging.info(f"Preferred Audio Codec: {self.preferred_audio_codec}")

        self.preferred_video_codec = os.getenv("PREFERRED_VIDEO_CODEC", "vp9")
        logging.info(f"Preferred Video Codec: {self.preferred_video_codec}")

        self.preferred_video_ext = os.getenv("PREFERRED_VIDEO_EXT", "mp4")
        logging.info(f"Preferred Video Ext: {self.preferred_video_ext}")

        self.embed_subs = bool(os.getenv("EMBED_SUBS", "False").lower() == "true")
        logging.info(f"Embed Subtitles: {self.embed_subs}")

        self.write_subs = bool(os.getenv("WRITE_SUBS", "False").lower() == "true")
        logging.info(f"Write Subtitles: {self.write_subs}")

        self.allow_auto_subs = bool(os.getenv("ALLOW_AUTO_SUBS", "True").lower() == "true")
        logging.info(f"Automatic Subtitles Enabled: {self.allow_auto_subs}")

        self.subtitle_format = os.getenv("SUBTITLE_FORMAT", "vtt")
        logging.info(f"Subtitle Format: {self.subtitle_format}")

        subtitle_langs_env = os.getenv("SUBTITLE_LANGUAGES", "en")
        self.subtitle_languages = [lang.strip() for lang in subtitle_langs_env.split(",") if lang.strip()]
        logging.info(f"Subtitle Languages: {self.subtitle_languages}")

        self.subtitle_config = {
            "subtitlesformat": "best",
            "subtitleslangs": self.subtitle_languages,
            "writeautomaticsub": self.allow_auto_subs,
            "writesubtitles": self.write_subs,
        }
        self.subtitle_pps = []
        if self.write_subs:
            self.subtitle_pps.append({"key": "FFmpegSubtitlesConvertor", "format": self.subtitle_format, "when": "before_dl"})
        if self.embed_subs:
            self.subtitle_pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": self.write_subs})

        self.folder_per_album = bool(os.getenv(PlaylistConfig.FOLDER_PER_ALBUM_ENV, PlaylistConfig.FOLDER_PER_ALBUM_DEFAULT).lower() == "true")
        logging.info(f"Folder Per Album: {self.folder_per_album}")

        self.topic_filename_format = os.getenv(PlaylistConfig.TOPIC_FILENAME_FORMAT_ENV, PlaylistConfig.TOPIC_FILENAME_FORMAT_DEFAULT)
        logging.info(f"Topic Filename Format: {self.topic_filename_format}")

        excluded_keywords = os.getenv(
            PlaylistConfig.EXCLUDED_RELEASE_KEYWORDS_ENV,
            PlaylistConfig.EXCLUDED_RELEASE_KEYWORDS_DEFAULT,
        )
        logging.info(f"Excluded Release Keywords: {excluded_keywords or '(disabled)'}")

        self.thread_count = int(os.getenv("THREAD_COUNT", "4"))
        logging.info(f"Thread Count: {self.thread_count}")

        for i in range(self.thread_count):
            worker = threading.Thread(target=self._process_queue, daemon=True, name=f"Worker-{i}")
            worker.start()
            logging.info(f"Started thread: {worker.name}")

        parsing_opts = {
            "quiet": True,
            "no_color": True,
            "extract_flat": True,
            "ignore_no_formats_error": True,
            "force_generic_extractor": False,
            "cachedir": "/temp/cache",
            "noprogress": True,
            "no_warnings": True,
        }
        self.ydl_for_parsing = yt_dlp.YoutubeDL(parsing_opts)
        self.playlist_resolver = PlaylistResolver(self.ydl_for_parsing, self.folder_per_album, self.topic_filename_format)

        self.temp_folder = "/temp"
        self.cleanup_temp_folder()

    def cleanup_temp_folder(self):
        try:
            removable_extensions = (".tmp", ".part", ".webp", ".ytdl", ".png", f".{self.subtitle_format}")
            for file_name in os.listdir(self.temp_folder):
                file_path = os.path.join(self.temp_folder, file_name)
                if os.path.isfile(file_path) and file_name.endswith(removable_extensions):
                    os.remove(file_path)
                    logging.info(f"Deleted file: {file_path}")

        except Exception as e:
            logging.error(f"Error cleaning up temporary folder: {e}")

    def add_to_queue(self, item_info):
        url = item_info.get("url", "")
        logging.info(f"Processing URL: {url}")

        if "&list=" in url:
            url = re.sub(r"&list=.*", "", url)

        channel_tabs = PlaylistResolver.fallback_urls(url)
        if channel_tabs:
            scan_id = self._scan_start(url)
            try:
                self._queue_channel_tabs(url, channel_tabs, item_info, lambda text: self._scan_update(scan_id, text))
            except DownloadCancelledException:
                logging.info(f"Channel scan cancelled: {url}")
            finally:
                self._scan_finish(scan_id)
            return

        try:
            info = self.ydl_for_parsing.extract_info(url, download=False)
        except Exception as e:
            logging.error(f"Error extracting info for {url}: {e}")
            self.socketio.emit("toast", {
                "title": "Failed to add item to the queue.",
                "body": f"Please check the URL.\n\n{e}",
            })
            return

        if not info:
            return
        if info.get("entries") is not None:
            queued = self._queue_playlist(info, item_info)
            if queued == 0:
                self.socketio.emit("toast", {
                    "title": PlaylistConfig.EMPTY_TOAST_TITLE,
                    "body": PlaylistConfig.EMPTY_TOAST_BODY.format(url=url),
                })
        else:
            self._enqueue_item(info, item_info)

    def _scan_start(self, url):
        """Add a placeholder row to the table while a channel is being scanned."""
        with self.lock:
            scan_id = max(self.all_items.keys(), default=-1) + 1
            self.all_items[scan_id] = {
                "id": scan_id,
                "title": f"Scanning channel: {url.split('?')[0]}",
                "url": None,
                "video_identifier": None,
                "status": "Scanning",
                "progress": "Starting...",
                "skipped": False,
            }
        self.socketio.emit("update_download_list", self.all_items)
        return scan_id

    def _scan_update(self, scan_id, text):
        with self.lock:
            item = self.all_items.get(scan_id)
            if item is None:
                raise DownloadCancelledException("Channel scan cancelled")
            item["progress"] = text
    
        self.socketio.emit("update_download_item", {"item": item})

    def _scan_finish(self, scan_id):
        """Remove the placeholder row; the real tracks (if any) are already in the table."""
        with self.lock:
            removed = self.all_items.pop(scan_id, None)
        if removed:
            self.socketio.emit("remove_download_item", {"id": scan_id})

    def _ytmusic_artist_entries(self, channel_url, channel_id=None, status=None):
        """Build a track list from an artist's YouTube Music albums and singles."""
        from ytmusicapi import YTMusic

        if not channel_id:
            match = PlaylistConfig.CHANNEL_ID_PATTERN.search(channel_url or "")
            channel_id = match.group(1) if match else None
        if not channel_id and "/@" in (channel_url or ""):
            tabs = PlaylistResolver.fallback_urls(channel_url)
            if tabs:
                home = self.ydl_for_parsing.extract_info(tabs[0].rsplit("/", 1)[0] + "/featured", download=False)
                channel_id = (home or {}).get("channel_id")
        if not channel_id:
            return None, []

        ytm = YTMusic()
        artist = ytm.get_artist(channel_id)
        entries, seen = [], set()

        for section in ("albums", "singles"):
            block = artist.get(section) or {}
            items = block.get("results") or []
            if block.get("browseId") and block.get("params"):
                items = ytm.get_artist_albums(block["browseId"], block["params"], limit=None)

            for number, item in enumerate(items, start=1):
                release_title = item.get("title")
                if status:
                    status(f"Reading {section} {number}/{len(items)}")
                if section == "albums" and PlaylistConfig.is_excluded_release(release_title):
                    logging.info(f"Skipping excluded album: {release_title}")
                    continue

                browse_id = item.get("browseId")
                if not browse_id or browse_id in seen:
                    continue
                seen.add(browse_id)

                try:
                    album = ytm.get_album(browse_id)
                except Exception as e:
                    logging.warning(f"Could not read release {release_title}: {e}")
                    continue

                album_title = album.get("title") or release_title
                if section == "albums" and PlaylistConfig.is_excluded_release(album_title):
                    logging.info(f"Skipping excluded album: {album_title}")
                    continue
                playlist_id = album.get("audioPlaylistId")
                if playlist_id:
                    entries.append({
                        "_type": "url",
                        "ie_key": "YoutubeTab",
                        "id": playlist_id,
                        "url": f"https://www.youtube.com/playlist?list={playlist_id}",
                        "title": album_title,
                    })
                else:
                    for track in album.get("tracks") or []:
                        if track.get("videoId"):
                            entries.append({
                                "_type": "url",
                                "ie_key": "Youtube",
                                "id": track["videoId"],
                                "url": f"https://www.youtube.com/watch?v={track['videoId']}",
                                "title": track.get("title"),
                            })

        name = artist.get("name")
        return (f"{name} - Topic" if name else None), entries

    def _queue_channel_tabs(self, original_url, candidate_urls, item_info, status=None):
        release_entries = []
        channel_title = None
        channel_id = None
        tab_errors = []

        for candidate_url in candidate_urls:
            try:
                logging.info(f"Extracting music releases: {candidate_url}")
                tab_info = self.ydl_for_parsing.extract_info(candidate_url, download=False)
                if not tab_info:
                    continue

                channel_title = (
                    channel_title
                    or tab_info.get("channel")
                    or tab_info.get("uploader")
                    or tab_info.get("title")
                )
                channel_id = channel_id or tab_info.get("channel_id")

                for entry in tab_info.get("entries") or []:
                    if not entry:
                        continue
                    release_title = entry.get("title")
                    if PlaylistConfig.is_excluded_release(release_title):
                        logging.info(f"Skipping excluded release: {release_title}")
                        continue
                    release_entries.append(entry)

            except Exception as e:
                tab_errors.append(f"{candidate_url}: {e}")
                logging.warning(f"Could not extract releases from {candidate_url}: {e}")

        combined_entries = []
        try:
            music_title, music_entries = self._ytmusic_artist_entries(
                original_url, channel_id=channel_id, status=status
            )
            if music_entries:
                combined_entries = music_entries
                channel_title = music_title or channel_title
        except DownloadCancelledException:
            raise
        except Exception as e:
            tab_errors.append(f"YouTube Music lookup: {e}")
            logging.warning(f"YouTube Music artist lookup failed for {original_url}: {e}")

        if not combined_entries:
            combined_entries = release_entries

        if not combined_entries:
            body = PlaylistConfig.EMPTY_TOAST_BODY.format(url=original_url)
            if tab_errors:
                body += "\n\n" + "\n".join(tab_errors)
            self.socketio.emit("toast", {
                "title": PlaylistConfig.EMPTY_TOAST_TITLE,
                "body": body,
            })
            return

        playlist_info = {
            "title": channel_title or "YouTube Music Releases - Topic",
            "entries": combined_entries,
        }

        queued = self._queue_playlist(
            playlist_info,
            item_info,
            flatten_folders=True,
            unique_songs=True,
            progress=(lambda number, total, title: status(f"Scanning releases {number}/{total}")) if status else None,
        )
        logging.info(
            f"Music release scan complete for {original_url}: "
            f"{len(combined_entries)} release entries, {queued} tracks queued"
        )
        if queued == 0:
            self.socketio.emit("toast", {
                "title": PlaylistConfig.EMPTY_TOAST_TITLE,
                "body": f"Music releases were found, but no individual tracks could be expanded for {original_url}.",
            })

    def _queue_playlist(self, playlist_info, item_info, flatten_folders=False, unique_songs=False, progress=None):
        base_folder = item_info.get("folder_name") or "Downloads"
        queued = 0
        for entry, subfolders, filename in self.playlist_resolver.resolve(
            playlist_info, flatten_folders=flatten_folders, unique_songs=unique_songs, progress=progress
        ):
            entry_url = entry.get("webpage_url") or entry.get("url")
            video_id = entry.get("id")
            with self.lock:
                duplicate = any(
                    (video_id and item.get("video_identifier") == video_id)
                    or (entry_url and item.get("url") == entry_url)
                    for item in self.all_items.values()
                )
            if duplicate:
                continue

            entry_info = dict(item_info)
            entry_info["filename"] = filename
            entry_info["folder_name"] = PlaylistConfig.FOLDER_SEPARATOR.join(
                [base_folder] + subfolders
            )
            self._enqueue_item(entry, entry_info)
            queued += 1

        logging.info(f"Queued {queued} individual item(s) from: {playlist_info.get('title')}")
        return queued

    def _enqueue_item(self, yt_info_dict, item_info):
        try:
            download_id = max(self.all_items.keys(), default=-1) + 1
            url = yt_info_dict.get("webpage_url") or yt_info_dict.get("url")
            if url and not str(url).startswith(("http://", "https://")):
                url = f"https://www.youtube.com/watch?v={url}"
            if not url:
                raise ValueError("Download item has no usable URL")

            item = {
                "video_identifier": yt_info_dict.get("id"),
                "id": download_id,
                "title": yt_info_dict.get("title"),
                "url": url,
                "status": "Pending",
                "progress": "0%",
                "folder_name": item_info.get("folder_name"),
                "filename": item_info.get("filename"),
                "download_settings": item_info.get("download_settings"),
                "audio_only": item_info.get("audio_only"),
                "skipped": False,
            }
            with self.lock:
                self.all_items[download_id] = item
                self.stop_signals[download_id] = threading.Event()
            self.download_queue.put(download_id)
            logging.info(f'Queued item: {item["title"]} with ID: {download_id}')
            self.socketio.emit("update_download_list", self.all_items)

        except Exception as e:
            logging.error(f"Error enqueuing item: {e}")
            logging.warning(f'Failed to add: {yt_info_dict.get("title")} to the queue.')

        else:
            logging.info(f'Added: {yt_info_dict.get("title")} to queue.')

    def _process_queue(self):
        while True:
            try:
                download_id = self.download_queue.get()
                logging.info(f"Processing download ID: {download_id} in thread {threading.current_thread().name}")

                if self.all_items[download_id]["skipped"]:
                    self.all_items[download_id]["status"] = "Cancelled"
                    logging.info(f"Item {download_id} marked as skipped.")
                    self.socketio.emit("update_download_item", {"item": self.all_items[download_id]})
                else:
                    self._download_item(download_id)

            except Exception as e:
                logging.error(f"Processing error for ID {download_id}: {e}")

            finally:
                self.download_queue.task_done()
                if self.download_queue.empty():
                    logging.info(f"Queue is empty.")

    def _download_item(self, download_id):
        item = self.all_items[download_id]
        item["status"] = "In Progress"
        self.socketio.emit("update_download_item", {"item": item})

        download_settings = item.get("download_settings")
        folder_name = item.get("folder_name")

        video_format_id = download_settings.get("video_format_id", {})
        audio_format_id = download_settings.get("audio_format_id", {})

        if item.get("audio_only"):
            download_format = f"{audio_format_id}/bestaudio/best"
        else:
            download_format = f"{video_format_id}+{audio_format_id}/bestvideo+bestaudio/best"

        item_title = re.sub(r'[<>:"/\\|?*]', "-", item.get("filename") or item.get("title"))
        final_path = f"/data/{folder_name}"
        expected_ext = download_settings.get("audio_ext", "m4a") if item.get("audio_only") else "mp4"
        
        if os.path.exists(os.path.join(final_path, f"{item_title}.{expected_ext}")):
            item["status"] = "Complete"
            item["progress"] = "Already exists"
            logging.info(f'Skipping, file already exists: {item.get("title")}')
            self.socketio.emit("update_download_item", {"item": item})
            return

        ydl_opts = {
            "ignore_no_formats_error": True,
            "noplaylist": True,
            "outtmpl": f"{item_title}.%(ext)s",
            "progress_hooks": [lambda d: self._progress_hook(d, download_id)],
            "ffmpeg_location": self.ffmpeg_location,
            "writethumbnail": True,
            "quiet": not self.verbose_ytdlp,
            "format": download_format,
            "updatetime": False,
            "live_from_start": True,
            "extractor_args": {"youtubetab": {"skip": ["authcheck"]}},
            "paths": {"home": final_path, "temp": self.temp_folder},
            "nooverwrites": True,
            "verbose": self.verbose_ytdlp,
            "no_mtime": True,
            "format_sort": [f"lang:{self.preferred_language}", f"acodec:{self.preferred_audio_codec}", "quality", "size", f"vcodec:{self.preferred_video_codec}", f"vext:{self.preferred_video_ext}"],
        }

        post_processors = [
            {"key": "SponsorBlock", "categories": ["sponsor"]},
            {"key": "ModifyChapters", "remove_sponsor_segments": ["sponsor"]},
        ]

        if item.get("audio_only"):
            audio_ext = download_settings.get("audio_ext", "m4a")
            post_processors.extend([{"key": "FFmpegExtractAudio", "preferredcodec": audio_ext, "preferredquality": "0"}])

        post_processors.append({"key": "FFmpegThumbnailsConvertor", "format": "png", "when": "before_dl"})
        post_processors.append({"key": "EmbedThumbnail"})
        post_processors.append({"key": "FFmpegMetadata"})

        if not item.get("audio_only"):
            ydl_opts["merge_output_format"] = "mp4"

        if self.cookies_file:
            ydl_opts["cookiefile"] = self.cookies_file

        if self.write_subs or self.embed_subs:
            ydl_opts.update(self.subtitle_config)
            post_processors.extend(self.subtitle_pps)

        ydl_opts["postprocessors"] = post_processors

        ydl = None
        try:
            logging.info(f'Starting {threading.current_thread().name} Download: {item.get("title")}')
            ydl = yt_dlp.YoutubeDL(ydl_opts)
            if self.trim_metadata:
                ydl.add_post_processor(helpers.TrimDescriptionPP(), when="before_dl")
            result = ydl.download([item["url"]])
            item["progress"] = "Done" if result == 0 else "Incomplete"
            item["status"] = "Complete"
            logging.info(f'Finished {threading.current_thread().name} Download: {item.get("title")}')

        except DownloadCancelledException:
            item["status"] = "Cancelled"
            logging.info(f'Download cancelled: {item.get("title")}')

        except Exception as e:
            item["status"] = f"Failed: {type(e).__name__}"
            item["progress"] = "Error"
            logging.error(f'Error downloading: {item.get("title")} - {str(e)}')

        finally:
            self.socketio.emit("update_download_item", {"item": item})
            if ydl is not None:
                ydl.close()

    def _progress_hook(self, d, download_id):
        if self.stop_signals[download_id].is_set():
            raise DownloadCancelledException("Cancelled")

        if d["status"] == "downloading":
            if random.randint(1, 10) != 1:
                return

            with self.lock:
                item = self.all_items[download_id]
                live = d.get("info_dict", {}).get("is_live", False)
                if live:
                    fragment_index_str = d.get("fragment_index", 1)
                    elapsed_str = re.sub(r"\x1b\[[0-9;]*m", "", d.get("_elapsed_str", "")).strip()
                    progress_message = f"Frag: {fragment_index_str} ({elapsed_str})"
                else:
                    percent_str = re.sub(r"\x1b\[[0-9;]*m", "", d.get("_percent_str", "")).strip()
                    speed_str = re.sub(r"\x1b\[[0-9;]*m", "", d.get("_speed_str", "")).strip()
                    progress_message = f"{percent_str} at {speed_str}"

                item["progress"] = progress_message
                item["status"] = "Downloading"
                self.socketio.emit("update_download_item", {"item": item})

        elif d["status"] == "finished":
            with self.lock:
                item = self.all_items[download_id]
                item["progress"] = "Downloaded"
                item["status"] = "Processing"
                logging.info(f'Download finished: {item.get("title")} - processing now')
                self.socketio.emit("update_download_item", {"item": item})

    def cancel_items(self, item_ids):
        with self.lock:
            for item_id in item_ids:
                if item_id in self.all_items:
                    self.all_items[item_id]["skipped"] = True
                    self.all_items[item_id]["status"] = "Cancelling"
                    logging.info(f"Item {item_id} marked for cancellation.")
                    if item_id in self.stop_signals:
                        self.stop_signals[item_id].set()
                    self.socketio.emit("update_download_item", {"item": self.all_items[item_id]})

    def remove_items(self, item_ids):
        with self.lock:
            for item_id in item_ids:
                if item_id in self.all_items:
                    logging.info(f"Removing item {item_id}")
                    if item_id in self.stop_signals:
                        self.stop_signals[item_id].set()
                    del self.all_items[item_id]
                    if item_id in self.stop_signals:
                        del self.stop_signals[item_id]
                    self.socketio.emit("remove_download_item", {"id": item_id})
