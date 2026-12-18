"""
Telegram channel media backup engine.

Runs inside the Android app via Chaquopy. Telethon is asyncio-based, so we
keep one event loop alive on a background thread and submit coroutines to it
from Kotlin (which calls the plain functions at the bottom of this file).
"""
import asyncio
import copy
import ctypes
import ctypes.util
import json
import os
import re
import threading
import time
import traceback

from telethon import TelegramClient, events, errors, utils, functions, types
from telethon.network import MTProtoSender
from telethon.tl.alltlobjects import LAYER
from telethon.tl.types import (
    MessageMediaWebPage, MessageMediaPoll, MessageMediaGeo, MessageMediaGeoLive,
    MessageMediaVenue, MessageMediaContact, MessageMediaDice, MessageMediaGame,
)

SKIP_MEDIA = (MessageMediaWebPage, MessageMediaPoll, MessageMediaGeo, MessageMediaGeoLive,
              MessageMediaVenue, MessageMediaContact, MessageMediaDice, MessageMediaGame)
PARALLEL = 3            # simultaneous downloads (default; the app can change it)
CHUNK = 1024 * 1024     # 1 MB, the largest piece Telegram hands out per request
CHUNKED_MIN = 4 * CHUNK # files at least this big are fetched in parallel pieces
CHUNK_WORKERS = 6       # pieces in flight per file
POOL_SIZE = 4           # extra connections per data centre, shared by all files


# ---------------------------------------------------------------------------
# Fast decryption. Telethon decrypts every chunk with AES-IGE. Without cryptg
# it falls back to pure Python, which caps downloads at a few hundred KB/s on a
# phone. Chaquopy's Python ships OpenSSL, so call its AES_ige_encrypt directly
# and hand it to Telethon in cryptg's place.
# ---------------------------------------------------------------------------
class _NativeAES:
    def __init__(self, lib):
        self.lib = lib
        class AES_KEY(ctypes.Structure):
            _fields_ = [("rd_key", ctypes.c_uint32 * 60), ("rounds", ctypes.c_uint)]
        self.KEY = AES_KEY
        lib.AES_set_encrypt_key.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.AES_set_decrypt_key.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
        lib.AES_ige_encrypt.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        lib.AES_ige_encrypt.restype = None

    def _run(self, data, key, iv, enc):
        k = self.KEY()
        (self.lib.AES_set_encrypt_key if enc else self.lib.AES_set_decrypt_key)(bytes(key), len(key) * 8, ctypes.byref(k))
        n = len(data)
        src = ctypes.create_string_buffer(bytes(data), n)
        dst = ctypes.create_string_buffer(n)
        ivb = ctypes.create_string_buffer(bytes(iv), len(iv))   # IGE updates the IV in place
        self.lib.AES_ige_encrypt(src, dst, n, ctypes.byref(k), ivb, 1 if enc else 0)
        return dst.raw

    def encrypt_ige(self, data, key, iv):
        return self._run(data, key, iv, True)

    def decrypt_ige(self, data, key, iv):
        return self._run(data, key, iv, False)


def _enable_fast_crypto():
    """Returns a short description of the decryption in use."""
    from telethon.crypto import aes as tl_aes
    if tl_aes.cryptg is not None:
        return "fast (cryptg)"
    try:
        import ssl  # noqa: F401  loads Python's own OpenSSL into the process
    except Exception:
        pass
    candidates = []
    try:
        with open("/proc/self/maps") as fh:
            for line in fh:
                path = line.rsplit(None, 1)[-1] if "/" in line else ""
                if "libcrypto" in os.path.basename(path) and path not in candidates:
                    candidates.append(path)
    except Exception:
        pass
    # Python's own copy first (inside the app), Android's system one last
    candidates.sort(key=lambda p: 0 if ("chaquopy" in p or "/data/" in p) else 1)
    candidates += [n for n in ("libcrypto_chaquopy.so", "libcrypto_python.so", "libcrypto.so.3",
                               "libcrypto.so.1.1", ctypes.util.find_library("crypto")) if n]
    plain = os.urandom(4096)
    key, iv = os.urandom(32), os.urandom(32)
    expected = tl_aes.AES.encrypt_ige(plain[:64], key, iv)   # pure-Python reference
    for c in candidates:
        try:
            impl = _NativeAES(ctypes.CDLL(c))
            if impl.encrypt_ige(plain[:64], key, iv) != expected:
                continue
            if impl.decrypt_ige(impl.encrypt_ige(plain, key, iv), key, iv) != plain:
                continue
            tl_aes.cryptg = impl
            return "fast (OpenSSL)"
        except Exception:
            continue
    return "slow (pure Python)"


CRYPTO = _enable_fast_crypto()
RESCAN_SECONDS = 1800   # in live mode, full catch-up scan every 30 min


class _Engine:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._run, name="tg-loop", daemon=True).start()
        self.client = None
        self.creds = None
        self.phone_hash = None
        self.stop_flag = False
        self.sync_task = None
        self.status = "Idle"
        self.listener = None
        self.handlers = []
        self.parallel = PARALLEL
        self.pools = {}            # dc_id -> [MTProtoSender]
        self.pool_lock = None
        self.rr = 0
        self.dl_bytes = 0          # for the speed readout
        self.speed_mark = (0, time.time())

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def call(self, coro, timeout=None):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    # ---------- status reporting ----------
    def report(self, text):
        self.status = text
        if self.listener is not None:
            try:
                self.listener.onStatus(text)
            except Exception:
                pass

    def file_saved(self, path):
        if self.listener is not None:
            try:
                self.listener.onFile(path)
            except Exception:
                pass

    # ---------- client ----------
    async def ensure_client(self, session_path, api_id, api_hash):
        creds = (session_path, int(api_id), api_hash.strip())
        if self.client is not None and self.creds == creds:
            if not self.client.is_connected():
                await self.client.connect()
            return self.client
        if self.client is not None:
            await self.client.disconnect()
        self.client = TelegramClient(
            creds[0], creds[1], creds[2],
            device_model="Android", app_version="TgBackup 1.0", system_version="Android",
        )
        self.creds = creds
        await self.client.connect()
        return self.client


E = _Engine()


def _safe(name, maxlen=80):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name)).strip(" .")
    return (name or "untitled")[:maxlen]


def _kind(msg):
    if msg.photo:
        return "Photos"
    if msg.video or msg.video_note or msg.gif:
        return "Videos"
    if msg.voice or msg.audio:
        return "Audio"
    return "Files"


def _filename(msg):
    f = msg.file
    base = f"{msg.date:%Y-%m-%d_%H%M%S}_{msg.id}"
    if f is not None and f.name:
        stem, ext = os.path.splitext(f.name)
        return f"{base}_{_safe(stem, 60)}{ext}"
    ext = (f.ext if f is not None and f.ext else "") or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    return base + ext


class _Channel:
    """Backup state for one channel (stored next to its files)."""

    def __init__(self, entity, root):
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(entity.id)
        self.entity = entity
        self.title = title
        self.dir = os.path.join(root, _safe(title))
        os.makedirs(self.dir, exist_ok=True)
        self.state_path = os.path.join(self.dir, ".tgbackup_state.json")
        self.state = {"last_id": 0, "files": 0, "bytes": 0}
        try:
            with open(self.state_path) as fh:
                self.state.update(json.load(fh))
        except Exception:
            pass
        self.lock = asyncio.Lock()

    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)

    def log_caption(self, msg, path):
        if not msg.message:
            return
        with open(os.path.join(self.dir, "captions.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": msg.id, "date": msg.date.isoformat(),
                                 "file": os.path.relpath(path, self.dir),
                                 "text": msg.message}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Parallel-piece downloads. download_media asks for one piece at a time over one
# connection. For big files, ask for several 1 MB pieces at once, spread over a
# small pool of connections to the file's data centre, and write each piece
# straight into place.
# ---------------------------------------------------------------------------
async def _new_sender(dc_id):
    c = E.client
    dc = await c._get_dc(dc_id)
    home = dc_id == c.session.dc_id
    sender = MTProtoSender(c.session.auth_key if home else None, loggers=c._log)
    await sender.connect(c._connection(dc.ip_address, dc.port, dc.id, loggers=c._log,
                                       proxy=c._proxy, local_addr=c._local_addr))
    init = copy.copy(c._init_request)
    if home:
        init.query = functions.help.GetConfigRequest()
    else:
        auth = await c(functions.auth.ExportAuthorizationRequest(dc_id))
        init.query = functions.auth.ImportAuthorizationRequest(id=auth.id, bytes=auth.bytes)
    await sender.send(functions.InvokeWithLayerRequest(LAYER, init))
    return sender


async def _pool(dc_id):
    if E.pool_lock is None:
        E.pool_lock = asyncio.Lock()
    async with E.pool_lock:
        senders = E.pools.get(dc_id)
        if not senders:
            senders = []
            for _ in range(POOL_SIZE):
                try:
                    senders.append(await _new_sender(dc_id))
                except errors.FloodWaitError:
                    break                          # use however many we got
            if not senders:
                raise ConnectionError("couldn't open download connections")
            E.pools[dc_id] = senders
        return senders


async def _drop_pool(dc_id=None):
    for d in ([dc_id] if dc_id is not None else list(E.pools)):
        for s in E.pools.pop(d, []):
            try:
                await s.disconnect()
            except Exception:
                pass


class _UseNormalDownload(Exception):
    pass


async def _fetch_chunked(msg, part):
    dc_id, location = utils.get_input_location(msg.media)
    size = msg.file.size
    senders = await _pool(dc_id)
    offsets = list(range(0, size, CHUNK))
    fd = os.open(part, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, size)

        async def worker():
            while offsets and not E.stop_flag:
                off = offsets.pop(0)
                E.rr += 1
                sender = senders[E.rr % len(senders)]
                req = functions.upload.GetFileRequest(location, offset=off, limit=CHUNK)
                try:
                    r = await E.client._call(sender, req)
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    await _drop_pool(dc_id)
                    raise
                if isinstance(r, types.upload.FileCdnRedirect):
                    raise _UseNormalDownload()
                expect = min(CHUNK, size - off)
                if len(r.bytes) != expect:
                    raise ConnectionError(f"short piece at {off}")
                os.pwrite(fd, r.bytes, off)

        tasks = [asyncio.ensure_future(worker()) for _ in range(min(CHUNK_WORKERS, len(offsets)))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    finally:
        os.close(fd)
    if E.stop_flag:
        os.remove(part)


async def _fetch(msg, part):
    f = msg.file
    if (f is not None and f.size and f.size >= CHUNKED_MIN
            and isinstance(msg.media, types.MessageMediaDocument)):
        try:
            return await _fetch_chunked(msg, part)
        except _UseNormalDownload:
            pass
        except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError,
                errors.FloodWaitError):
            raise
        except (ConnectionError, OSError, asyncio.TimeoutError):
            raise
        except errors.RPCError:
            pass                                    # anything odd: fall back below
    await E.client.download_media(msg, file=part)


async def _download(ch, msg, sem):
    if not msg.media or isinstance(msg.media, SKIP_MEDIA) or msg.file is None:
        return
    folder = os.path.join(ch.dir, _kind(msg))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, _filename(msg))
    if os.path.exists(path):
        return
    part = path + ".part"
    async with sem:
        for attempt in range(5):
            if E.stop_flag:
                return
            try:
                await _fetch(msg, part)
                break
            except errors.FloodWaitError as fw:
                E.report(f"Telegram asked us to wait {fw.seconds}s…")
                await asyncio.sleep(fw.seconds + 1)
            except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
                msg = await E.client.get_messages(ch.entity, ids=msg.id)
                if msg is None or not msg.media:
                    return
            except (ConnectionError, OSError, asyncio.TimeoutError):
                await asyncio.sleep(5 * (attempt + 1))
        else:
            return
    if not os.path.exists(part):
        return
    os.replace(part, path)
    ch.state["files"] += 1
    ch.state["bytes"] += os.path.getsize(path)
    E.dl_bytes += os.path.getsize(path)
    ch.log_caption(msg, path)
    E.file_saved(path)


async def _catch_up(ch):
    """Download everything newer than the last message we finished."""
    async with ch.lock:
        sem = asyncio.Semaphore(E.parallel)
        batch = []

        async def flush():
            if not batch:
                return
            await asyncio.gather(*(_download(ch, m, sem) for m in batch))
            if not E.stop_flag:
                ch.state["last_id"] = max(ch.state["last_id"], batch[-1].id)
                ch.save()
            batch.clear()
            b0, t0 = E.speed_mark
            now = time.time()
            speed = ""
            if now - t0 >= 1 and E.dl_bytes > b0:
                speed = f" · {(E.dl_bytes - b0) / (now - t0) / 1048576:.1f} MB/s"
            if now - t0 >= 10:
                E.speed_mark = (E.dl_bytes, now)
            E.report(f"{ch.title}: {ch.state['files']} files "
                     f"({ch.state['bytes'] / 1048576:.0f} MB), up to post #{ch.state['last_id']}{speed}")

        E.report(f"{ch.title}: checking for new media…")
        async for m in E.client.iter_messages(ch.entity, min_id=ch.state["last_id"], reverse=True):
            if E.stop_flag:
                break
            batch.append(m)
            if len(batch) >= 20:
                await flush()
        await flush()


async def _sync(channels, root, live):
    E.stop_flag = False
    E.report(f"Decryption: {CRYPTO}")
    E.speed_mark = (E.dl_bytes, time.time())
    chans = []
    seen = set()
    loaded_dialogs = False
    try:
        for ref in channels:
            try:
                ent = await E.client.get_entity(ref)
            except Exception as ex:
                # A chat picked from the list is opened by numeric id; if the
                # session lost its cached access hash, reload the chat list once.
                if isinstance(ref, int) and not loaded_dialogs:
                    loaded_dialogs = True
                    try:
                        await E.client.get_dialogs()
                        ent = await E.client.get_entity(ref)
                    except Exception as ex2:
                        E.report(f"Can't open chat '{ref}': {ex2}")
                        continue
                else:
                    E.report(f"Can't open chat '{ref}': {ex}")
                    continue
            pid = utils.get_peer_id(ent)
            if pid in seen:                      # picked and also typed in
                continue
            seen.add(pid)
            chans.append(_Channel(ent, root))
        if not chans:
            E.report("No channels could be opened. Check the names/links.")
            return

        for ch in chans:
            if E.stop_flag:
                return
            await _catch_up(ch)

        if not live:
            E.report("Backup complete ✓ " + "; ".join(
                f"{c.title}: {c.state['files']} files" for c in chans))
            return

        by_id = {utils.get_peer_id(c.entity): c for c in chans}

        async def on_new(event):
            ch = by_id.get(event.chat_id)
            if ch is not None:
                await _catch_up(ch)

        E.client.add_event_handler(on_new, events.NewMessage(chats=[c.entity for c in chans]))
        E.handlers.append(on_new)
        E.report("Live sync on — waiting for new posts. " + "; ".join(
            f"{c.title}: {c.state['files']} files" for c in chans))

        last = time.time()
        while not E.stop_flag:
            await asyncio.sleep(2)
            if not E.client.is_connected():
                try:
                    await E.client.connect()
                except Exception:
                    await asyncio.sleep(20)
                    continue
            if time.time() - last > RESCAN_SECONDS:
                last = time.time()
                for ch in chans:
                    await _catch_up(ch)
                E.report("Live sync on — waiting for new posts.")
    except asyncio.CancelledError:
        pass
    except Exception as ex:
        E.report(f"Error: {ex}")
        traceback.print_exc()
    finally:
        for h in E.handlers:
            E.client.remove_event_handler(h)
        E.handlers.clear()
        await _drop_pool()
        if E.stop_flag:
            E.report("Stopped.")


# ===================== functions called from Kotlin =====================

def init(session_path, api_id, api_hash):
    """Connect; returns True if this phone is already logged in."""
    async def go():
        c = await E.ensure_client(session_path, api_id, api_hash)
        return await c.is_user_authorized()
    return E.call(go(), 60)


def send_code(phone):
    async def go():
        r = await E.client.send_code_request(phone.strip())
        E.phone_hash = r.phone_code_hash
    try:
        E.call(go(), 60)
        return "ok"
    except Exception as ex:
        return f"error: {ex}"


def sign_in(phone, code):
    async def go():
        await E.client.sign_in(phone.strip(), code.strip(), phone_code_hash=E.phone_hash)
    try:
        E.call(go(), 60)
        return "ok"
    except errors.SessionPasswordNeededError:
        return "password"
    except Exception as ex:
        return f"error: {ex}"


def sign_in_password(password):
    try:
        E.call(E.client.sign_in(password=password), 60)
        return "ok"
    except Exception as ex:
        return f"error: {ex}"


def me():
    try:
        u = E.call(E.client.get_me(), 30)
        return (u.first_name or "") + (f" (@{u.username})" if u.username else "")
    except Exception:
        return ""


def list_chats(root):
    """Every group and channel the account is in, as a JSON list for the picker.

    Each item: {"id": marked peer id, "title", "kind": "Group"|"Channel",
    "members": int|None, "files": files already backed up}.
    Fetching the dialogs also caches each chat's access hash in the session,
    so the numeric ids can be opened later by start_sync.
    """
    async def go():
        out = []
        async for d in E.client.iter_dialogs(ignore_migrated=True):
            if not (d.is_group or d.is_channel):
                continue
            ent = d.entity
            if getattr(ent, "left", False) or getattr(ent, "deactivated", False):
                continue
            title = d.name or getattr(ent, "username", None) or str(ent.id)
            files = 0
            try:
                with open(os.path.join(root, _safe(title), ".tgbackup_state.json")) as fh:
                    files = int(json.load(fh).get("files", 0))
            except Exception:
                pass
            out.append({
                "id": utils.get_peer_id(ent),
                "title": title,
                "kind": "Group" if d.is_group else "Channel",
                "members": getattr(ent, "participants_count", None),
                "files": files,
            })
        return out
    try:
        return json.dumps(E.call(go(), 180))
    except Exception as ex:
        return json.dumps({"error": str(ex)})


def start_sync(channels_text, root, live, listener, parallel=PARALLEL):
    """Start backing up. channels_text: one @name / t.me link / id per line."""
    E.listener = listener
    E.parallel = max(1, min(10, int(parallel)))
    if is_running():
        return "already running"
    refs = []
    for line in re.split(r"[\n,]+", channels_text or ""):
        line = line.strip()
        if not line:
            continue
        m = re.match(r"(?:https?://)?(?:t|telegram)\.me/(?:s/)?(c/\d+|[^/?#]+)", line)
        if m:
            g = m.group(1)
            if g.startswith("c/"):              # private channel link t.me/c/123/45
                line = "-100" + g[2:]
            elif g != "joinchat" and not g.startswith("+"):
                line = g                         # public @username
        if re.fullmatch(r"-?\d+", line):
            line = int(line)
        refs.append(line)
    if not refs:
        return "no channels"
    os.makedirs(root, exist_ok=True)

    def create():
        E.sync_task = E.loop.create_task(_sync(refs, root, bool(live)))
    E.loop.call_soon_threadsafe(create)
    return "started"


def is_running():
    return E.sync_task is not None and not E.sync_task.done()


def wait():
    """Block until the current sync finishes (used by the service thread)."""
    while is_running():
        time.sleep(1)


def stop():
    E.stop_flag = True


def status():
    return E.status


def logout():
    try:
        stop()
        E.call(_drop_pool(), 30)
        E.call(E.client.log_out(), 30)
    except Exception:
        pass
