"""Anonim, açıkça sunulan medya adresleri için küçük çözümleyiciler."""

import asyncio
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
from html.parser import HTMLParser
from urllib.parse import urljoin

import guvenlik
import medya_ag

SAYFA_SINIRI = 1024 * 1024
_TARAYICI_SINIRI = threading.BoundedSemaphore(1)


class CozumEngeli(Exception):
    """Çözümleyiciler arasında devam etmeden kullanıcıya bildirilecek hata."""


def _video_metadata(veri):
    if isinstance(veri, list):
        for oge in veri:
            yield from _video_metadata(oge)
    elif isinstance(veri, dict):
        tur = veri.get("@type", [])
        if tur == "VideoObject" or (isinstance(tur, list) and "VideoObject" in tur):
            yield veri.get("contentUrl")
        yield from _video_metadata(veri.get("@graph"))


class _HTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.adresler = []
        self.baz = ""
        self.video = False
        self.json_parcalari = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" and not self.baz:
            self.baz = a.get("href") or ""
        if tag == "video":
            self.video = True
        if tag == "video" or (tag == "source" and self.video):
            self.adresler.append(a.get("src"))
        if tag == "meta" and (a.get("property") in ("og:video", "og:video:url", "og:video:secure_url")
                              or a.get("itemprop") == "contentUrl"):
            self.adresler.append(a.get("content"))
        if tag == "script" and a.get("type") == "application/ld+json":
            self.json_parcalari = []

    def handle_data(self, data):
        if self.json_parcalari is not None:
            self.json_parcalari.append(data)

    def handle_endtag(self, tag):
        if tag == "video":
            self.video = False
        if tag == "script" and self.json_parcalari is not None:
            try:
                self.adresler.extend(_video_metadata(json.loads("".join(self.json_parcalari))))
            except (ValueError, RecursionError):
                pass
            self.json_parcalari = None


def html_adresleri(veri, adres):
    ayrac = _HTML()
    ayrac.feed(veri.decode("utf-8", "replace"))
    baz = urljoin(adres, ayrac.baz)
    return list(dict.fromkeys(urljoin(baz, a) for a in ayrac.adresler if isinstance(a, str) and a.strip()))


def html_coz(adres, basliklar):
    with guvenlik.guvenli_ac(adres, basliklar) as cevap:
        return html_adresleri(cevap.read(SAYFA_SINIRI), cevap.geturl())


def ytdlp_coz(adres, yukseklik):
    try:
        import yt_dlp
        from yt_dlp.networking import Response
        from yt_dlp.networking.common import Request
        from yt_dlp.networking.exceptions import HTTPError, TransportError
    except ImportError:
        return None
    son = time.monotonic() + 20

    class KontrolluYDL(yt_dlp.YoutubeDL):
        def urlopen(self, req):
            if isinstance(req, str):
                req = Request(req)
            kalan = son - time.monotonic()
            if kalan <= 0:
                raise TransportError("Sayfa çözümleme zaman aşımına uğradı.")
            # Extractor istekleri de aynı DNS/redirect denetiminden geçer. Oturum başlıkları aktarılmaz.
            try:
                cevap = guvenlik.guvenli_ac(req.url, req.headers, min(7, kalan), metod=req.method,
                                            veri=req.data, yerel=False, deneme=1)
            except urllib.error.HTTPError as e:
                raise HTTPError(Response(e, e.url, e.headers, e.code, e.reason)) from e
            except (guvenlik.GuvenlikHatasi, OSError) as e:
                raise TransportError(str(e), cause=e) from e
            return Response(cevap, cevap.geturl(), cevap.headers, cevap.status, cevap.reason)

    h = yukseklik
    secenekler = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        "cachedir": False, "retries": 0, "extractor_retries": 0,
        "format": (f"b[vcodec^=avc1][height<={h}]/bv*[vcodec^=avc1][height<={h}]+ba"
                   f"/b[height<={h}]/bv*[height<={h}]+ba/b"),
    }
    try:
        with KontrolluYDL(secenekler) as ydl:
            bilgi = ydl.extract_info(adres, download=False)
    except yt_dlp.utils.DownloadError as e:
        mesaj = str(e).lower()
        if "drm" in mesaj:
            raise CozumEngeli("Video DRM korumalı.") from e
        if re.search(r"sign in|log[ -]?in|authentication|http error (401|403)", mesaj):
            raise CozumEngeli("Video giriş istiyor veya erişime izin vermiyor.") from e
        return None
    if not bilgi:
        return None
    if bilgi.get("_type") == "playlist":
        bilgi = next((e for e in bilgi.get("entries") or [] if e), {})
    parcalar = bilgi.get("requested_formats") or [bilgi]
    if bilgi.get("_has_drm") or any(p.get("has_drm") for p in parcalar):
        raise CozumEngeli("Video DRM korumalı.")
    if any(not p.get("url") for p in parcalar):
        return None
    # CDN'e yalnız User-Agent ile git. Referer, Cookie ve Authorization oturum taşıyabilir.
    girdiler = [(p["url"], {k: v for k, v in (p.get("http_headers") or bilgi.get("http_headers") or {}).items()
                          if k.lower() == "user-agent"}) for p in parcalar]
    return girdiler, f"yt-dlp / {bilgi.get('extractor_key') or 'Genel'}"


def playwright_coz(adres, basliklar):
    if not guvenlik.AYAR["playwright"]:
        return [], False
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError as e:
        raise CozumEngeli("Playwright kurulu değil. README'deki isteğe bağlı kuruluma bakın.") from e
    if not _TARAYICI_SINIRI.acquire(timeout=8):
        raise CozumEngeli("Tarayıcı başka bir kaynağı çözüyor. Biraz sonra tekrar deneyin.")

    async def calistir():
        # Playwright rotalarının dışına çıkan istekler dinlemeyen bir porta gider.
        with socket.socket() as engel:
            engel.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{engel.getsockname()[1]}"
            async with async_playwright() as arac:
                try:
                    tarayici = await arac.chromium.launch(
                        chromium_sandbox=True, timeout=6000,
                        proxy={"server": proxy, "bypass": "<-loopback>"},
                        args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                              "--disable-quic", "--disable-background-networking"])
                except Error as e:
                    raise CozumEngeli("Chromium başlatılamadı. Playwright tarayıcı kurulumunu kontrol edin.") from e
                try:
                    baglam = await tarayici.new_context(service_workers="block", accept_downloads=False)
                    await baglam.route_web_socket("**/*", lambda ws: ws.close())
                    return await asyncio.wait_for(_sayfayi_calistir(baglam, adres, basliklar), 10)
                finally:
                    await tarayici.close()

    try:
        return asyncio.run(calistir())
    except asyncio.TimeoutError as e:
        raise CozumEngeli("Tarayıcıda açık medya arama süresi doldu.") from e
    except Error as e:
        raise CozumEngeli("Tarayıcı sayfayı okuyamadı.") from e
    finally:
        _TARAYICI_SINIRI.release()


def _mp4_dosyasi(veri):
    """Üst düzey MP4 kutularına bakarak fMP4 başlangıç/parça verisini ayır."""
    i, kutular = 0, set()
    while i + 8 <= len(veri):
        boyut = int.from_bytes(veri[i:i + 4], "big")
        kutular.add(veri[i + 4:i + 8])
        if boyut == 1:
            if i + 16 > len(veri):
                break
            boyut = int.from_bytes(veri[i + 8:i + 16], "big")
            if boyut < 16:
                break
        if boyut < 8:
            break
        i += boyut
    return b"mdat" in kutular and b"moof" not in kutular


def _tarayici_cevabi(url, basliklar, metod, sinir, zaman_asimi):
    try:
        with guvenlik.guvenli_ac(url, basliklar, zaman_asimi, metod=metod, yerel=False, deneme=1) as cevap:
            ct = cevap.headers.get("Content-Type", "")
            ilk = cevap.read(min(sinir, 4096))
            tur = medya_ag.tur_belirle(ilk, ct)
            gelen = {k: v for k, v in cevap.headers.items() if k.lower() in
                     ("content-type", "content-range", "access-control-allow-origin",
                      "cross-origin-resource-policy", "content-security-policy")}
            veri = ilk + cevap.read(sinir - len(ilk) + 1)
            tam_mp4 = tur == "mp4" and _mp4_dosyasi(veri)
            aday = cevap.geturl() if tur in ("hls", "dash", "mkv") or tam_mp4 else None
            if len(veri) > sinir:
                return 0, {}, b"", aday, sinir
            return cevap.status, gelen, veri, aday, len(veri)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, {}, b"", None, 0
    except (OSError, guvenlik.GuvenlikHatasi, http.client.HTTPException, ValueError):
        return 0, {}, b"", None, 0


async def _sayfayi_calistir(baglam, adres, basliklar):
    gozlenen = []
    son = time.monotonic() + 8
    kalan_istek = 28
    kalan_bayt = 10 * 1024 * 1024
    koruma = False
    istek_siniri = asyncio.Semaphore(3)

    async def istek(rota):
        nonlocal kalan_istek, kalan_bayt, koruma
        r = rota.request
        if (r.method not in ("GET", "HEAD")
                or r.resource_type not in ("document", "script", "stylesheet", "xhr", "fetch", "media")):
            return await rota.abort()
        async with istek_siniri:
            kalan = son - time.monotonic()
            if kalan <= 0 or kalan_istek <= 0 or kalan_bayt <= 0:
                return await rota.abort()
            kalan_istek -= 1
            sinir = min(kalan_bayt, 4 * 1024 * 1024)
            kalan_bayt -= sinir
            giden = {**basliklar, **{k: r.headers[k] for k in ("range", "accept", "origin") if k in r.headers}}
            kod, gelen, veri, aday, okunan = await asyncio.to_thread(
                _tarayici_cevabi, r.url, giden, r.method, sinir, min(kalan, 3))
            kalan_bayt += sinir - okunan
            if aday:
                gozlenen.append(aday)
            if kod in (401, 403) and r.resource_type in ("document", "media"):
                koruma = True
            if not kod:
                return await rota.abort()
            await rota.fulfill(status=kod, headers=gelen, body=veri)

    await baglam.add_init_script("""window.__evXtreamEncrypted = false;
        document.addEventListener('encrypted', () => { window.__evXtreamEncrypted = true }, true);""")
    await baglam.route("**/*", istek)
    sayfa = await baglam.new_page()
    await sayfa.goto(adres, wait_until="commit", timeout=5500)
    durum = {}
    while time.monotonic() < son and not koruma:
        durum = await sayfa.evaluate("""() => {
            const videolar = [...document.querySelectorAll('video')];
            return { koruma: window.__evXtreamEncrypted || videolar.some(v => v.mediaKeys),
                     urls: videolar.flatMap(v => [v.currentSrc, v.src,
                        ...[...v.querySelectorAll('source[src]')].map(s => s.src)]).filter(Boolean),
                     html: videolar.length > 0 };
        }""")
        if durum.get("koruma"):
            koruma = True
            break
        if any(u.startswith(("http:", "https:")) for u in durum["urls"]) or (durum["html"] and gozlenen):
            await asyncio.sleep(0.35)
            if await sayfa.evaluate("() => window.__evXtreamEncrypted || [...document.querySelectorAll('video')].some(v => v.mediaKeys)"):
                koruma = True
            # Blob, ağ isteği tamamlandıktan sonra eklenebilir.
            durum["urls"] += await sayfa.evaluate(
                "() => [...document.querySelectorAll('video')].map(v => v.currentSrc || v.src).filter(Boolean)")
            break
        await asyncio.sleep(0.15)
    if koruma:
        raise CozumEngeli("Video DRM korumalı, giriş istiyor veya erişime izin vermiyor.")
    urls = durum.get("urls", [])
    blob = any(u.startswith("blob:") for u in urls)
    return list(dict.fromkeys(urls + (gozlenen if durum.get("html") else []))), blob
