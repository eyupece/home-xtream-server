"""FFmpeg ve TV için kontrollü medya/manifest aktarımı."""

import http.client
import os
import re
import secrets
import threading
import urllib.error
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import guvenlik

MANIFEST_SINIRI = 2 * 1024 * 1024
MIME_HLS = "application/vnd.apple.mpegurl"
MIME_DASH = "application/dash+xml"
HLS_MIME = {MIME_HLS, "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}
PROTOKOLLER = "http,tcp"
_ORTAM_PROXY = "xtream.invalid"
_DASH_ADRES = {"media", "initialization", "sourceURL", "index", "bitstreamSwitching"}
_HLS_URI = re.compile(r'(?<=\bURI=)"([^"\r\n]+)"')


def tur_belirle(bas, ct=""):
    ct = (ct or "").split(";")[0].strip().lower()
    metin = bas[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if metin.startswith(b"#extm3u") or ct in HLS_MIME:
        return "hls"
    if b"<mpd" in metin or ct == MIME_DASH:
        return "dash"
    if len(bas) >= 12 and bas[4:8] == b"ftyp":
        return "mp4"
    if len(bas) > 376 and bas[0] == bas[188] == bas[376] == 0x47:
        return "ts"
    if bas[:4] == b"\x1a\x45\xdf\xa3":
        return "mkv"
    if bas[:4] == b"RIFF" and bas[8:12] == b"AVI ":
        return "avi"
    if bas[:3] == b"FLV":
        return "flv"
    if (ct in ("text/html", "application/xhtml+xml")
            or b"<html" in metin or metin.startswith(b"<!doctype html")):
        return "html"
    return {"video/mp4": "mp4", "video/quicktime": "mp4", "video/mp2t": "ts",
            "video/webm": "mkv"}.get(ct, "bilinmiyor")


def _adres(baz, deger):
    adres = urljoin(baz, deger)
    hata = guvenlik.url_bicim_hatasi(adres)
    if hata:
        raise guvenlik.GuvenlikHatasi(f"Manifest alt kaynağı: {hata}")
    return adres


def sinirli_oku(cevap, sinir, bas=b""):
    veri = bas + cevap.read(sinir - len(bas) + 1)
    if len(veri) > sinir:
        raise guvenlik.GuvenlikHatasi("Kaynak veri boyutu sınırı aşıldı.")
    return veri


def hls_satirlari(veri):
    satirlar = veri.decode("utf-8-sig").splitlines()
    if not satirlar or satirlar[0].strip() != "#EXTM3U":
        raise guvenlik.GuvenlikHatasi("Geçersiz HLS manifesti.")
    for satir in satirlar:
        satir = satir.strip()
        if satir.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            yontem = next((a for a in satir.partition(":")[2].split(",")
                          if a.startswith("METHOD=")), "")
            if yontem != "METHOD=NONE" or "URI=" in satir:
                raise guvenlik.GuvenlikHatasi("Şifreli veya DRM korumalı HLS desteklenmiyor.")
        if satir.startswith(("#EXT-X-DEFINE:", "#EXT-X-CONTENT-STEERING:")):
            raise guvenlik.GuvenlikHatasi("Değişkenli veya yönlendirmeli HLS profili desteklenmiyor.")
    return satirlar


_VOD_ETIKETLERI = {"#EXTM3U", "#EXTINF", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-ENDLIST",
                   "#EXT-X-MEDIA-SEQUENCE", "#EXT-X-DISCONTINUITY", "#EXT-X-DISCONTINUITY-SEQUENCE",
                   "#EXT-X-PLAYLIST-TYPE", "#EXT-X-BYTERANGE", "#EXT-X-MAP", "#EXT-X-INDEPENDENT-SEGMENTS",
                   "#EXT-X-START", "#EXT-X-GAP", "#EXT-X-PROGRAM-DATE-TIME"}


def hls_yaz(veri, baz, yerellestir, *, vod=False):
    yeni = []
    for satir in hls_satirlari(veri):
        satir = satir.strip()
        if satir and not satir.startswith("#"):
            satir = yerellestir(_adres(baz, satir))
        elif satir.startswith("#"):
            if vod and satir.partition(":")[0] not in _VOD_ETIKETLERI:
                continue
            satir = _HLS_URI.sub(lambda m: '"' + yerellestir(_adres(baz, m[1])) + '"', satir)
        yeni.append(satir)
    return ("\n".join(yeni) + "\n").encode()


def dash_yaz(veri, baz, yerellestir):
    if re.search(br"<!DOCTYPE|<!ENTITY", veri, re.I) or b"\x00" in veri:
        raise guvenlik.GuvenlikHatasi("DASH XML bildirimleri desteklenmiyor.")
    kok = ET.fromstring(veri)
    if kok.tag.rsplit("}", 1)[-1] != "MPD":
        raise guvenlik.GuvenlikHatasi("Geçersiz DASH manifesti.")
    for eleman in kok.iter():
        ad = eleman.tag.rsplit("}", 1)[-1]
        if ad == "ContentProtection":
            raise guvenlik.GuvenlikHatasi("Şifreli veya DRM korumalı DASH desteklenmiyor.")
        if ad in ("Location", "PatchLocation", "UTCTiming") or any(
                k.startswith(("{http://www.w3.org/1999/xlink}", "{http://www.w3.org/XML/1998/namespace}"))
                for k in eleman.attrib):
            raise guvenlik.GuvenlikHatasi("Dış referanslı DASH profili desteklenmiyor.")

    def duzenle(eleman, adres):
        bazlar = [e for e in eleman if e.tag.rsplit("}", 1)[-1] == "BaseURL"]
        if bazlar:
            adres = _adres(adres, (bazlar[0].text or "").strip())
            bazlar[0].text = yerellestir(adres)
            for alternatif in bazlar[1:]:
                eleman.remove(alternatif)
        for ad in eleman.attrib.keys() & _DASH_ADRES:
            eleman.set(ad, yerellestir(_adres(adres, eleman.get(ad))))
        for e in eleman:
            if e.tag.rsplit("}", 1)[-1] != "BaseURL":
                duzenle(e, adres)

    duzenle(kok, baz)
    return ET.tostring(kok, encoding="utf-8")


def hls_sonlu(adres, basliklar, yukseklik):
    """Tek ses/video içeren sonlu medya listesini seç. Canlı ve belirsiz listeleri ayır."""
    tek_parca = True
    for _ in range(3):
        with guvenlik.guvenli_ac(adres, basliklar) as cevap:
            adres = cevap.geturl()
            veri = sinirli_oku(cevap, MANIFEST_SINIRI)
        satirlar = [s.strip() for s in hls_satirlari(veri)]
        if "#EXT-X-ENDLIST" in satirlar and any(s.startswith("#EXTINF:") for s in satirlar):
            return adres, tek_parca
        varyantlar = []
        for satir, sonraki in zip(satirlar, satirlar[1:]):
            if not satir.startswith("#EXT-X-STREAM-INF:") or not sonraki or sonraki.startswith("#"):
                continue
            coz = re.search(r"(?:[:,])RESOLUTION=\d+x(\d+)", satir)
            h = int(coz[1]) if coz else 0
            kodekler = re.search(r'(?:[:,])CODECS="([^"]*)"', satir)
            kodekler = kodekler[1].lower() if kodekler else ""
            # Yalnız ses taşıyan varyant (ör. sadece "mp4a.40.2") video için uygun değildir.
            video_var = not kodekler or bool(re.search(r"\b(?:avc|hvc|hev|vp0?9|av01|mp4v)", kodekler))
            # Eski ana listeler RESOLUTION yazmayabilir. Çözünürlük bilinmiyorsa varyant elenmez;
            # gerçek çözünürlük sonraki ffprobe analizinde (plan_cikar) denetlenir.
            boyut_uygun = h <= yukseklik if h else True
            uygun = bool(video_var and boyut_uygun
                         and not re.search(r"(?:[:,])(?:AUDIO|VIDEO|SUBTITLES)=", satir))
            bant = re.search(r"(?:[:,])BANDWIDTH=(\d+)", satir)
            # Sıralama: uygunluk, bilinen çözünürlük, bant genişliği
            varyantlar.append((uygun, video_var, h, int(bant[1]) if bant else 0, sonraki))
        if not varyantlar:
            return None
        uygun, _, _, _, secilen = max(varyantlar)
        tek_parca = tek_parca and uygun
        adres = _adres(adres, secilen)
    return None


def kopyala(cevap, cikti, bas=b""):
    if bas:
        cikti.write(bas)
    while veri := cevap.read(64 * 1024):
        cikti.write(veri)


# FFmpeg'in ağ erişimi bu loopback aktarıcısına yönlendirilir. Proxy yalnız kendi
# oturum yollarını tanır. Demuxer kaynakları aynı denetimli taşıyıcıdan geçer.
_oturumlar = {}
_kilit = threading.Lock()
_sunucu = None


class _Aktarici(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class _Istek(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        basladi = False
        try:
            u = urlsplit(self.path)
            if u.scheme != "http" or u.netloc not in (_ORTAM_PROXY, _ORTAM_PROXY + ":80"):
                return self.send_error(403)
            _, anahtar, i, sema, sunucu, yol = u.path.split("/", 5)
            with _kilit:
                basliklar = _oturumlar[anahtar][int(i)]
            adres = urlunsplit((sema, unquote(sunucu), "/" + yol, u.query, ""))
            basliklar = dict(basliklar)
            if self.headers.get("Range"):
                basliklar["Range"] = self.headers["Range"]
            with guvenlik.guvenli_ac(adres, basliklar) as cevap:
                bas = cevap.read(4096)
                tur = tur_belirle(bas, cevap.headers.get("Content-Type"))
                if tur in ("hls", "dash"):
                    veri = sinirli_oku(cevap, MANIFEST_SINIRI, bas)
                    yaz = hls_yaz if tur == "hls" else dash_yaz
                    veri = yaz(veri, cevap.geturl(), lambda a: _yerel_adres(anahtar, i, a))
                    self.send_response(200)
                    self.send_header("Content-Type", MIME_HLS if tur == "hls" else MIME_DASH)
                    self.send_header("Content-Length", str(len(veri)))
                    self.end_headers()
                    basladi = True
                    self.wfile.write(veri)
                else:
                    self.send_response(cevap.status)
                    for ad in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        if deger := cevap.headers.get(ad):
                            self.send_header(ad, deger)
                    self.end_headers()
                    basladi = True
                    kopyala(cevap, self.wfile, bas)
        except urllib.error.HTTPError as e:
            with e:
                self.send_error(e.code)
        except guvenlik.GuvenlikHatasi:
            self.send_error(403)
        except (KeyError, IndexError, ValueError, ET.ParseError):
            self.send_error(400)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (OSError, http.client.HTTPException):
            if not basladi:
                self.send_error(502)


def _yerel_adres(anahtar, i, adres):
    u = urlsplit(adres)
    return urlunsplit(("http", _ORTAM_PROXY,
                       f"/{anahtar}/{i}/{u.scheme}/{quote(u.netloc, safe='')}{u.path or '/'}",
                       u.query, ""))


@contextmanager
def ffmpeg_ag(girdiler):
    global _sunucu
    anahtar = secrets.token_urlsafe(18)
    with _kilit:
        if _sunucu is None:
            _sunucu = _Aktarici(("127.0.0.1", 0), _Istek)
            threading.Thread(target=_sunucu.serve_forever, daemon=True).start()
        _oturumlar[anahtar] = [b for _, b in girdiler]
        port = _sunucu.server_port
    try:
        ortam = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        ortam["http_proxy"] = f"http://127.0.0.1:{port}"
        yield [_yerel_adres(anahtar, i, u) for i, (u, _) in enumerate(girdiler)], ortam
    finally:
        with _kilit:
            _oturumlar.pop(anahtar, None)


def kapat():
    global _sunucu
    with _kilit:
        sunucu, _sunucu = _sunucu, None
        _oturumlar.clear()
    if sunucu is not None:
        sunucu.shutdown()
        sunucu.server_close()
