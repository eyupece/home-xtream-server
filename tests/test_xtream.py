import base64
import contextlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlencode, urlsplit

import guvenlik
import kaynak
import medya_ag
import panel
import sayfa_cozucu
import server

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NSPLAYER = "NSPlayer/9.0.0.2980"
ACIK_VIDEO = "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"


class KararTesti(unittest.TestCase):
    def test_url_bicimi(self):
        for adres in ("blob:https://example.com/id", "file:///tmp/video.mp4", "http://[",
                      "https://user:pass@example.com/x", "http://example.com:0",
                      "http://example.com\\x", "http://exa\nmple.com", "http://[fe80::1%25ETH]"):
            with self.subTest(adres=adres):
                self.assertIsNotNone(guvenlik.url_bicim_hatasi(adres))
        self.assertIsNone(guvenlik.url_bicim_hatasi("https://example.com/video?id=1"))

    def test_dns_tum_sonuclari_kontrol_eder(self):
        bilgiler = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
                    for ip in ("8.8.8.8", "127.0.0.1")]
        with patch("socket.getaddrinfo", return_value=bilgiler):
            with self.assertRaises(guvenlik.GuvenlikHatasi):
                guvenlik.hedef_kontrol("https://example.com")

    def test_csrf(self):
        jeton = guvenlik.csrf_jetonu()
        self.assertTrue(guvenlik.csrf_gecerli(jeton, "http://ev:8000", None, "ev:8000"))
        self.assertFalse(guvenlik.csrf_gecerli(jeton, "http://baska", None, "ev:8000"))
        self.assertFalse(guvenlik.csrf_gecerli(jeton, "http://[", None, "ev:8000"))
        self.assertFalse(guvenlik.csrf_gecerli("ş" * 32, None, None, "ev:8000"))

    def test_imza_turu(self):
        self.assertEqual(medya_ag.tur_belirle(b"\0\0\0\x20ftypmp42"), "mp4")
        self.assertEqual(medya_ag.tur_belirle(b"\xef\xbb\xbf#EXTM3U"), "hls")
        self.assertEqual(medya_ag.tur_belirle(b"<?xml version='1.0'?><MPD>"), "dash")
        self.assertEqual(medya_ag.tur_belirle(b"<html>"), "html")
        self.assertEqual(kaynak.mod_belirle("https://example.com/a.m3u8?x=1"), "akis")

    def test_codec_ve_720_1080_siniri(self):
        video = dict(codec_type="video", codec_name="h264", pix_fmt="yuv420p", profile="High", height=720)
        with patch.dict(guvenlik.AYAR, maks_yukseklik=720):
            self.assertTrue(kaynak._video_kopyalanabilir(video))
            self.assertFalse(kaynak._video_kopyalanabilir({**video, "height": 1080}))
            self.assertFalse(kaynak._video_kopyalanabilir({**video, "codec_name": "hevc"}))
            self.assertFalse(kaynak._video_kopyalanabilir({**video, "pix_fmt": "yuv420p10le"}))
            self.assertIs(kaynak._video_sec([video, {**video, "height": 1080}]), video)
        with patch.dict(guvenlik.AYAR, maks_yukseklik=1080):
            self.assertTrue(kaynak._video_kopyalanabilir({**video, "height": 1080}))
            self.assertFalse(kaynak._video_kopyalanabilir({**video, "height": 2160}))
        self.assertTrue(kaynak._ses_kopyalanabilir({"codec_name": "aac", "channels": 2}))
        self.assertFalse(kaynak._ses_kopyalanabilir({"codec_name": "aac", "channels": 6}))

    def test_metadata_ve_base(self):
        html = b"""<base href="/alt/"><video><source src="film"></video>
            <audio><source src="ses"></audio><meta property="og:video" content="/og">
            <script type="application/ld+json">
              {"@graph":[{"@type":"VideoObject","contentUrl":"meta"}]}
            </script>"""
        self.assertEqual(sayfa_cozucu.html_adresleri(html, "https://example.com/sayfa"),
                         ["https://example.com/alt/film", "https://example.com/og", "https://example.com/alt/meta"])

    def test_manifest_koruma(self):
        for veri in (b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="anahtar"\n',
                     b'#EXTM3U\nfile:///tmp/segment.ts\n'):
            with self.subTest(veri=veri), self.assertRaises(guvenlik.GuvenlikHatasi):
                medya_ag.hls_yaz(veri, "https://example.com/hls", str)
        with self.assertRaises(guvenlik.GuvenlikHatasi):
            medya_ag.dash_yaz(b'<MPD><Period><ContentProtection/></Period></MPD>',
                              "https://example.com/dash", str)

    def test_cache_ttl_ve_lru(self):
        cache = kaynak._Onbellek(10, 2)
        with patch("kaynak.time.monotonic", return_value=100) as simdi:
            cache.koy("a", 1)
            cache.koy("b", 2)
            cache.al("a")
            cache.koy("c", 3)
            self.assertIsNone(cache.al("b"))
            self.assertEqual(cache.al("a"), 1)
            simdi.return_value = 111
            cache.koy("yeni", 4)
            self.assertEqual(list(cache.veri), ["yeni"])

    def test_bayt_araliklari(self):
        for baslik, beklenen in (("bytes=0-5", (206, 0, 5)), ("bytes=-3", (206, 7, 9)),
                                  ("bytes=5-", (206, 5, 9)), ("bytes=10-", (416, 10, 9)),
                                  ("bytes=-0", (416, 10, 9)), ("bytes=7-3", (200, 0, 9)),
                                  ("bytes=abc", (200, 0, 9)), ("bytes=0-2,4-5", (200, 0, 9))):
            with self.subTest(baslik=baslik):
                self.assertEqual(server._bayt_araligi(baslik, 10), beklenen)

    def test_stderr_sinirli_son(self):
        islem = Mock(stderr=io.BytesIO(b"x" * 150_000 + b"\nson hata\n"))
        with patch("kaynak._kayit") as log:
            kaynak._stderr_topla(islem)
        metin = log.call_args.args[0]
        self.assertLess(len(metin), 625)
        self.assertIn("son hata", metin)

    def test_es_zamanli_surecler_ve_kapanis(self):
        komut = [sys.executable, "-c", "import time; time.sleep(10)"]
        surecler = []
        bariyer = threading.Barrier(3)

        def baslat():
            bariyer.wait(timeout=5)
            surecler.append(kaynak.akis_baslat(("tv1", "film"), komut, os.environ.copy()))

        with patch("kaynak._kapaniyor", False):
            calisanlar = [threading.Thread(target=baslat) for _ in range(2)]
            for t in calisanlar:
                t.start()
            bariyer.wait(timeout=5)
            for t in calisanlar:
                t.join(6)
            try:
                self.assertEqual(len(surecler), 2)
                self.assertEqual(sum(s.poll() is None for s in surecler), 1)
                eski = next(s for s in surecler if s.poll() is not None)
                kaynak.akis_bitir(("tv1", "film"), eski)
                self.assertEqual(kaynak.aktif_surec_sayisi(), 1)
                baska = kaynak.akis_baslat(("tv2", "film"), komut, os.environ.copy())
                surecler.append(baska)
                self.assertEqual(kaynak.aktif_surec_sayisi(), 2)
                kaynak.hepsini_kapat()
                self.assertTrue(all(s.poll() is not None for s in surecler))
                with self.assertRaises(kaynak.KaynakHatasi):
                    kaynak.akis_baslat(("tv1", "film"), komut, os.environ.copy())
            finally:
                for s in surecler:
                    kaynak.akis_bitir(("tv1", "film"), s)


class KeepAliveTesti(unittest.TestCase):
    def test_connection_close_yansitmayan_http11_govdesi(self):
        veri = os.urandom(200_000)

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # "Connection: close" yanıta yansıtılmaz, bağlantı açık kalır

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(veri)))
                self.end_headers()
                self.wfile.write(veri)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), H) as httpd:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            hedef = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", httpd.server_port))]
            try:
                with patch("guvenlik.hedef_kontrol", return_value=hedef):
                    with guvenlik.guvenli_ac(f"http://keepalive.test:{httpd.server_port}/v.mp4") as cevap:
                        self.assertFalse(cevap.will_close)
                        self.assertEqual(cevap.read(), veri)
            finally:
                httpd.shutdown()


@contextlib.contextmanager
def calistir(uygulama, handler):
    with uygulama(("127.0.0.1", 0), handler) as httpd:
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            t.join(5)


class SessizHandler(server.Handler):
    def log_message(self, *_):
        pass


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg ve ffprobe gerekli")
class EntegrasyonTesti(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sinif_kaynaklari = contextlib.ExitStack()
        cls.addClassCleanup(cls.sinif_kaynaklari.close)
        cls.dizin = Path(cls.sinif_kaynaklari.enter_context(tempfile.TemporaryDirectory()))
        cls._fixture_uret()
        cls.istekler = []
        cls.sayac = 0
        cls.kaynak_http = cls.sinif_kaynaklari.enter_context(calistir(ThreadingHTTPServer, cls._kaynak_handler()))
        cls.port = cls.kaynak_http.server_port
        cls.orijin = f"http://fixture.test:{cls.port}"
        cls.sinif_kaynaklari.enter_context(patch("guvenlik.hedef_kontrol", side_effect=cls._fixture_dns))
        cls.sinif_kaynaklari.enter_context(patch("server.kayit_yaz"))
        cls.sinif_kaynaklari.enter_context(patch("kaynak._kayit"))
        cls.tv = cls.sinif_kaynaklari.enter_context(calistir(server.Sunucu, SessizHandler))
        cls.addClassCleanup(medya_ag.kapat)

    @classmethod
    def _fixture_uret(cls):
        def ff(*arg):
            subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *arg],
                           cwd=cls.dizin, check=True, timeout=35)
        ff("-f", "lavfi", "-i", "testsrc2=s=640x360:r=12",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4",
           "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-g", "12", "-c:a", "aac", "-movflags", "+faststart", "film.mp4")
        ff("-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=12", "-t", "1",
           "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", "buyuk.mp4")
        ff("-i", "film.mp4", "-c", "copy", "-f", "hls", "-hls_playlist_type", "vod",
           "-hls_time", "1", "-hls_segment_filename", "seg%02d.ts", "vod.m3u8")
        ff("-i", "film.mp4", "-c", "copy", "-f", "hls", "-hls_playlist_type", "vod",
           "-hls_flags", "single_file", "-hls_time", "1", "bayt.m3u8")
        ff("-i", "film.mp4", "-c", "copy", "-f", "dash", "-seg_duration", "1", "dash.mpd")
        cls.dosya = (cls.dizin / "film.mp4").read_bytes()

    @classmethod
    def _fixture_dns(cls, adres, **kw):
        u = urlsplit(adres)
        if u.hostname == "fixture.test" and u.port == cls.port:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                     ("127.0.0.1", cls.port))]
        return _GERCEK_DNS(adres, **kw)

    @classmethod
    def _kaynak_handler(cls):
        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                yol = urlsplit(self.path).path
                cls.istekler.append((self.command, yol, self.headers.get("Range"), self.headers.get("Cookie")))
                if yol in ("/redirect", "/engelli-yonlendirme"):
                    self.send_response(302)
                    hedef = f"{cls.orijin}/asset" if yol == "/redirect" else "http://127.0.0.1:1/test"
                    self.send_header("Location", hedef)
                    self.end_headers()
                    return
                if yol == "/gecici":
                    cls.sayac += 1
                    if cls.sayac == 1:
                        self.send_error(503)
                        return
                elif yol == "/giris":
                    self.send_error(401)
                    return
                sayfalar = {
                    "/html": '<video><source src="/asset"></video>',
                    "/dinamik": """<html><body><script>setTimeout(() => {
                        const v = document.createElement('video'); document.body.append(v);
                        v.src = '/asset'; }, 50);</script></body></html>""",
                    "/acik-blob": """<html><body><script>
                        const v = document.createElement('video'); document.body.append(v);
                        fetch('/acik.mp4').then(r => r.blob()).then(b => v.src = URL.createObjectURL(b));
                        </script></body></html>""",
                    "/blob": """<html><body><script>
                        const v = document.createElement('video'); document.body.append(v);
                        fetch('/asset').then(r => r.blob()).then(b => v.src = URL.createObjectURL(b));
                        </script></body></html>""",
                }
                if yol in sayfalar:
                    veri, tur = sayfalar[yol].encode(), "text/html"
                elif yol == "/kontrollu-mpd":
                    veri = (cls.dizin / "dash.mpd").read_bytes().replace(
                        b'init-stream$RepresentationID$.m4s', b'/engelli-yonlendirme?u=.m4s')
                    tur = "application/dash+xml"
                elif yol == "/kontrollu-hls":
                    veri = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n/engelli-yonlendirme.ts\n#EXT-X-ENDLIST\n"
                    veri = veri.replace(b"engelli-yonlendirme.ts", b"engelli-yonlendirme?u=.ts")
                    tur = "application/octet-stream"
                elif yol == "/kesintili":
                    veri = (cls.dizin / "vod.m3u8").read_bytes().replace(
                        b"#EXTINF", b"#EXT-X-DISCONTINUITY\n#EXTINF", 1)
                    tur = "application/octet-stream"
                elif yol == "/hls-master-eski":
                    # Eski Apple örnekleri gibi: RESOLUTION yok, yalnız ses içeren varyant en yüksek bantta
                    veri = (b'#EXTM3U\n'
                            b'#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=400000,CODECS="mp4a.40.2, avc1.4d401e"\n/manifest\n'
                            b'#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=900000,CODECS="mp4a.40.2"\n/sadece-ses\n')
                    tur = "application/octet-stream"
                elif yol in ("/live", "/hls-master"):
                    veri = ((cls.dizin / "vod.m3u8").read_bytes().replace(b"#EXT-X-ENDLIST", b"")
                            if yol == "/live" else
                            b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=640x360\n/manifest\n")
                    tur = "application/octet-stream"
                else:
                    ad = {"/asset": "film.mp4", "/manifest": "vod.m3u8", "/mpd": "dash.mpd",
                          "/gecici": "film.mp4", "/1080": "buyuk.mp4"}.get(yol, yol.strip("/"))
                    dosya = cls.dizin / ad
                    if not dosya.is_file() or not ad:
                        self.send_error(404)
                        return
                    veri, tur = dosya.read_bytes(), "application/octet-stream"
                tam = len(veri)
                kod, bas, son = server._bayt_araligi(self.headers.get("Range"), tam)
                if kod == 416:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{tam}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(kod)
                self.send_header("Content-Type", tur)
                self.send_header("Accept-Ranges", "bytes")
                if kod == 206:
                    self.send_header("Content-Range", f"bytes {bas}-{son}/{tam}")
                    veri = veri[bas:son + 1]
                self.send_header("Content-Length", str(len(veri)))
                self.end_headers()
                if self.command != "HEAD":
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        self.wfile.write(veri)

        return FixtureHandler

    def setUp(self):
        self.kaynaklar = contextlib.ExitStack()
        self.addCleanup(self.kaynaklar.close)
        self.kaynaklar.enter_context(patch.dict(guvenlik.AYAR, hls_vod_sarma=False, playwright=False, maks_yukseklik=1080))
        self.kaynaklar.enter_context(patch.object(kaynak, "_hazir_onbellek", kaynak._Onbellek(120)))
        self.kaynaklar.enter_context(patch.object(kaynak, "_ts_onbellek", kaynak._Onbellek(120)))
        self.kaynaklar.enter_context(patch.object(kaynak, "_baslangiclar", {}))
        self.calisma = Path(self.kaynaklar.enter_context(tempfile.TemporaryDirectory()))
        self.link = self.calisma / "linkler.txt"
        self.kaynaklar.enter_context(patch.object(server, "LINK_DOSYASI", self.link))
        self.kaynaklar.enter_context(patch.object(server, "FILM_KLASORU", self.calisma / "Filmler"))
        self.kaynaklar.enter_context(patch.dict(panel._ayar, dosya=self.link))
        self.istekler.clear()

    def _istek(self, yol, metod="GET", baslik=None, govde=None):
        baglanti = http.client.HTTPConnection("127.0.0.1", self.tv.server_port, timeout=45)
        try:
            baglanti.request(metod, yol, govde, {"User-Agent": NSPLAYER, **(baslik or {})})
            cevap = baglanti.getresponse()
            return cevap.status, cevap.headers, cevap.read()
        finally:
            baglanti.close()

    def _oynatma_adresi(self, yol, uzanti="ts", tur="movie"):
        adres = self.orijin + yol
        self.link.write_text(f"Film | {adres}\n", encoding="utf-8")
        fid = server.kararli_id("link:" + adres, 9_000_000)
        return f"/{tur}/{server.KULLANICI}/{server.SIFRE}/{fid}.{uzanti}"

    def test_uzantisiz_mp4_hls_dash_ve_web(self):
        for yol, tur, mod in (("/asset", "mp4", "dogrudan"), ("/manifest", "hls", "akis"),
                              ("/mpd", "dash", "akis"), ("/html", "mp4", "sayfa")):
            with self.subTest(yol=yol):
                rapor = kaynak.kaynak_incele(self.orijin + yol)
                self.assertEqual(rapor.get("durum"), "tamam", rapor)
                self.assertEqual((rapor["tur_kodu"], rapor["onerilen_mod"]), (tur, mod))

    def test_range_ve_head_mp4_proxy_nsplayer(self):
        yol = self._oynatma_adresi("/redirect", "mp4")
        self.assertTrue(kaynak.hazir_kaynak(self.orijin + "/redirect")["dogrudan"])
        self.istekler.clear()
        with patch("kaynak.akis_baslat") as ffmpeg:
            kod, h, veri = self._istek(yol, "HEAD")
            self.assertEqual((kod, h["Content-Type"], int(h["Content-Length"]), veri),
                             (200, "video/mp4", len(self.dosya), b""))
            self.assertTrue(all(m == "HEAD" for m, *_ in self.istekler))
            kod, h, veri = self._istek(yol, baslik={"Range": "bytes=200-700"})
            self.assertEqual((kod, h["Content-Range"], veri),
                             (206, f"bytes 200-700/{len(self.dosya)}", self.dosya[200:701]))
            kod, h, veri = self._istek(yol, baslik={"Range": "bytes=99999999-"})
            self.assertEqual((kod, h["Content-Range"], veri), (416, f"bytes */{len(self.dosya)}", b""))
            ffmpeg.assert_not_called()

    def test_dogrudan_yonlendirme_onbellegi(self):
        yol = self._oynatma_adresi("/redirect", "mp4")
        kaynak.hazir_kaynak(self.orijin + "/redirect")
        self.kaynaklar.enter_context(patch.object(server, "_yonlendirmeler", kaynak._Onbellek(600, 16)))
        self.istekler.clear()
        with patch("kaynak.akis_baslat") as ffmpeg:
            for bas in (0, 1000, 5000):
                kod, h, veri = self._istek(yol, baslik={"Range": f"bytes={bas}-{bas + 99}"})
                self.assertEqual((kod, veri), (206, self.dosya[bas:bas + 100]))
            ffmpeg.assert_not_called()
        yollar = [y for m, y, *_ in self.istekler if m == "GET"]
        # İlk istek yönlendirmeyi izler; sonraki sarmalar doğrudan son adrese gider.
        self.assertEqual(yollar.count("/redirect"), 1, yollar)
        self.assertEqual(yollar.count("/asset"), 3, yollar)

    def test_yerel_range_ve_head(self):
        server.FILM_KLASORU.mkdir()
        (server.FILM_KLASORU / "film.mp4").write_bytes(b"0123456789")
        fid = server.kararli_id("film.mp4", 9_000_000)
        yol = f"/movie/{server.KULLANICI}/{server.SIFRE}/{fid}.mp4"
        kod, h, veri = self._istek(yol, baslik={"Range": "bytes=-3"})
        self.assertEqual((kod, h["Content-Range"], veri), (206, "bytes 7-9/10", b"789"))
        kod, h, veri = self._istek(yol, "HEAD", {"Range": "bytes=-3"})
        self.assertEqual((kod, h["Content-Length"], veri), (200, "10", b""))

    def test_mpeg_ts_varsayilan_ve_head_ag_yok(self):
        for hedef in ("/manifest", "/mpd"):
            with self.subTest(hedef=hedef):
                yol = self._oynatma_adresi(hedef)
                with patch("kaynak.hazir_kaynak") as plan:
                    kod, h, veri = self._istek(yol, "HEAD")
                    self.assertEqual((kod, h["Content-Type"], veri), (200, "video/mp2t", b""))
                    plan.assert_not_called()
                kod, h, veri = self._istek(yol)
                self.assertEqual((kod, h["Content-Type"], veri[:1]), (200, "video/mp2t", b"\x47"))
                if hedef == "/manifest":
                    # Sonlu HLS: parçalar tek TS dosyası olarak birleştirilir, boyut bilinir (sarma)
                    self.assertEqual(int(h["Content-Length"]), len(self._birlesik_beklenen("vod.m3u8")))
                else:
                    # DASH: FFmpeg ile uzunluğu bilinmeyen akış
                    self.assertIsNone(h.get("Content-Length"))

    def test_720_kucultme_panel_ve_gercek_cikti(self):
        guvenlik.AYAR["maks_yukseklik"] = 720
        yol = self._oynatma_adresi("/1080", "mp4")
        rapor = kaynak.kaynak_incele(self.orijin + "/1080", "dogrudan")
        self.assertEqual((rapor.get("onerilen_mod"), rapor.get("donusum")), ("akis", True), rapor)
        kod, h, veri = self._istek(yol)
        self.assertEqual((kod, h["Content-Type"]), (200, "video/mp2t"))
        cikti = self.calisma / "cikti.ts"
        cikti.write_bytes(veri)
        sonuc = subprocess.check_output([FFPROBE, "-v", "error", "-select_streams", "v:0",
                                          "-show_entries", "stream=height", "-of", "json", str(cikti)], timeout=10)
        self.assertEqual(json.loads(sonuc)["streams"][0]["height"], 720)

    def test_hls_vod_segment_sarma_ve_bayt_araligi(self):
        guvenlik.AYAR["hls_vod_sarma"] = True
        yol = self._oynatma_adresi("/hls-master", "m3u8")
        kod, h, veri = self._istek(yol)
        self.assertEqual((kod, h["Content-Type"]), (200, medya_ag.MIME_HLS), veri[:300])
        parcalar = [s for s in veri.decode().splitlines() if s.startswith("/hls/")]
        self.assertEqual(len(parcalar), 4)
        self.assertIsNone(kaynak.hazir_kaynak(self.orijin + "/hls-master", "akis")["vod_adresi"])
        for indis in (3, 0):
            kod, _, veri = self._istek(parcalar[indis])
            self.assertEqual((kod, veri), (200, (self.dizin / f"seg{indis:02}.ts").read_bytes()))
        yol = self._oynatma_adresi("/bayt.m3u8", "m3u8")
        kod, h, veri = self._istek(yol)
        self.assertEqual((kod, h["Content-Type"]), (200, medya_ag.MIME_HLS), veri[:300])
        parcalar = [s for s in veri.decode().splitlines() if s.startswith("/hls/")]
        self.assertGreater(len(parcalar), 1)
        self.assertEqual(len(set(parcalar)), 1)
        parca = parcalar[0]
        kod, h, veri = self._istek(parca, baslik={"Range": "bytes=100-199"})
        self.assertEqual((kod, veri), (206, (self.dizin / "bayt.ts").read_bytes()[100:200]))

    def test_hls_cozunurluk_yazmayan_ana_liste(self):
        sonuc = medya_ag.hls_sonlu(self.orijin + "/hls-master-eski", kaynak.BASLIKLAR, 1080)
        self.assertEqual(sonuc, (self.orijin + "/manifest", True))
        self.kaynaklar.enter_context(patch.dict(guvenlik.AYAR, hls_vod_sarma=True))
        hazir = kaynak.hazir_kaynak(self.orijin + "/hls-master-eski")
        self.assertEqual(hazir["vod_adresi"], self.orijin + "/manifest")
        # 360p fixture: 240p sınırında ffprobe denetimi VOD yolunu reddeder, TS akışı kalır
        self.kaynaklar.enter_context(patch.dict(guvenlik.AYAR, maks_yukseklik=240))
        self.assertIsNone(kaynak.hazir_kaynak(self.orijin + "/hls-master-eski", yenile=True)["vod_adresi"])

    def _birlesik_beklenen(self, liste):
        """Medya listesindeki parçaları (bayt aralıkları dahil) diskteki dosyalardan birleştirir."""
        veri, aralik, son = b"", None, {}
        for satir in (self.dizin / liste).read_text().splitlines():
            if satir.startswith("#EXT-X-BYTERANGE:"):
                n, _, o = satir.split(":", 1)[1].partition("@")
                aralik = (int(n), int(o) if o else None)
            elif satir and not satir.startswith("#"):
                icerik = (self.dizin / satir).read_bytes()
                if aralik:
                    n, o = aralik
                    o = son.get(satir, 0) if o is None else o
                    son[satir] = o + n
                    icerik = icerik[o:o + n]
                veri += icerik
                aralik = None
        return veri

    def test_hls_ts_birlestirme_ve_sarma(self):
        for kaynak_yolu, liste in (("/manifest", "vod.m3u8"), ("/bayt.m3u8", "bayt.m3u8")):
            with self.subTest(liste=liste):
                beklenen = self._birlesik_beklenen(liste)
                yol = self._oynatma_adresi(kaynak_yolu, "ts")
                with patch("kaynak.akis_baslat") as ffmpeg:
                    kod, h, veri = self._istek(yol, baslik={"Range": "bytes=0-"})
                    self.assertEqual((kod, int(h["Content-Length"]), h["Content-Type"]),
                                     (206, len(beklenen), "video/mp2t"))
                    self.assertEqual(veri, beklenen)
                    # Parça sınırını aşan bir sarma
                    bas, son = len(beklenen) // 3, 2 * len(beklenen) // 3
                    kod, h, veri = self._istek(yol, baslik={"Range": f"bytes={bas}-{son}"})
                    self.assertEqual((kod, h["Content-Range"], veri),
                                     (206, f"bytes {bas}-{son}/{len(beklenen)}", beklenen[bas:son + 1]))
                    kod, h, _ = self._istek(yol, baslik={"Range": f"bytes={len(beklenen) + 5}-"})
                    self.assertEqual(kod, 416)
                    kod, h, veri = self._istek(yol, "HEAD")
                    self.assertEqual((kod, int(h["Content-Length"]), veri), (200, len(beklenen), b""))
                    ffmpeg.assert_not_called()
                rapor = kaynak.kaynak_incele(self.orijin + kaynak_yolu)
                self.assertTrue(rapor["ts_birlesik"], rapor)
                self.assertIn("ileri/geri sarma kullanılabilir", rapor["islem"])

    def test_baslangic_birlesik_hls_ve_ffmpeg(self):
        # Birleşik HLS: 2. saniyeyi içeren parçadan başlar, boyut buna göre küçülür
        satirlar = (self.dizin / "vod.m3u8").read_text().splitlines()
        sureler = [float(x.split(":")[1].split(",")[0]) for x in satirlar if x.startswith("#EXTINF:")]
        dosyalar = [x for x in satirlar if x and not x.startswith("#")]
        gecen, ilk = 0.0, 0
        while gecen + sureler[ilk] <= 2:
            gecen += sureler[ilk]
            ilk += 1
        self.assertGreater(ilk, 0)
        beklenen = b"".join((self.dizin / d).read_bytes() for d in dosyalar[ilk:])
        yol = self._oynatma_adresi("/manifest", "ts")
        kaynak.baslangic_ayarla(self.orijin + "/manifest", 2)
        with patch("kaynak.akis_baslat") as ffmpeg:
            kod, h, veri = self._istek(yol)
            self.assertEqual((kod, int(h["Content-Length"]), veri), (200, len(beklenen), beklenen))
            self.assertEqual(int(self._istek(yol, "HEAD")[1]["Content-Length"]), len(beklenen))
            ffmpeg.assert_not_called()
        # FFmpeg akışı (DASH): -ss ile girdi tarafında atlanır
        yol = self._oynatma_adresi("/mpd", "ts")
        kaynak.baslangic_ayarla(self.orijin + "/mpd", 2)
        kod, h, veri = self._istek(yol)
        self.assertEqual(kod, 200)
        cikti = self.calisma / "baslangicli.ts"
        cikti.write_bytes(veri)
        sure = float(subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                     str(cikti)], capture_output=True, text=True, check=True).stdout)
        self.assertLess(sure, 3.2)  # 4 sn'lik kaynağın 2. saniyesinden (anahtar kareye göre) başlar
        kaynak.baslangic_ayarla(self.orijin + "/mpd", 0)
        self.assertEqual(kaynak.baslangic_al(self.orijin + "/mpd"), 0)

    def test_panel_baslangic_formu(self):
        auth = base64.b64encode(f"{server.KULLANICI}:{server.SIFRE}".encode()).decode()
        baslik = {"Authorization": "Basic " + auth, "Origin": f"http://127.0.0.1:{self.tv.server_port}"}
        adres = self.orijin + "/manifest"
        self.link.write_text(f"Kayıt | {adres}\n", encoding="utf-8")
        satir = panel.linkleri_listele()[0]
        panel.test_baslat(adres, "")
        son = time.monotonic() + 15
        while (panel._rapor(satir) or {}).get("durum") == "calisiyor" and time.monotonic() < son:
            time.sleep(.05)
        satir = panel.linkleri_listele()[0]
        self.assertIn('name="baslangic"', panel._baslangic_html(satir))

        def gonder(deger, jeton=None):
            form = {"h": satir["ozet"], "baslangic": deger, "jeton": jeton or guvenlik.csrf_jetonu()}
            kod, h, _ = self._istek("/ekle/baslangic", "POST", baslik, urlencode(form))
            return kod, unquote(h.get("Location", ""))

        self.assertEqual(gonder("0:02", jeton="yanlis")[0], 403)
        self.assertIn("hata=", gonder("abc")[1])
        self.assertIn("süresinden", gonder("15")[1])  # 4 sn'lik kayıtta 15 dk
        self.assertEqual(kaynak.baslangic_al(adres), 0)
        self.assertIn("0:02", gonder("0:02")[1])
        self.assertEqual(kaynak.baslangic_al(adres), 2)
        self.assertIn("TV'de 0:02", panel._baslangic_html(satir))
        self.assertIn("sıfırlandı", gonder("0")[1])
        self.assertEqual(kaynak.baslangic_al(adres), 0)

    def test_hls_ts_birlestirme_uygun_degilse_ffmpeg(self):
        # Kesintili liste uç uca eklenemez; Canlı bölümü de her zaman FFmpeg akışını kullanır
        self.assertIsNone(medya_ag.ts_parcalari(self.orijin + "/kesintili", kaynak.BASLIKLAR))
        for kaynak_yolu, tur in (("/kesintili", "movie"), ("/manifest", "live")):
            with self.subTest(kaynak=kaynak_yolu, tur=tur):
                yol = self._oynatma_adresi(kaynak_yolu, "ts", tur)
                with patch("kaynak.akis_baslat", side_effect=kaynak.KaynakHatasi("ffmpeg cagrildi")) as ffmpeg:
                    kod, _, _ = self._istek(yol)
                self.assertEqual(kod, 502)
                ffmpeg.assert_called_once()

    def test_hls_canli_ayri(self):
        guvenlik.AYAR["hls_vod_sarma"] = True
        plan = kaynak.hazir_kaynak(self.orijin + "/live")
        self.assertEqual((plan["zaman_turu"], plan["vod_adresi"]), ("canli", None))
        self.assertIsNone(medya_ag.hls_sonlu(self.orijin + "/live", kaynak.BASLIKLAR, 1080))

    def test_reddedilen_yonlendirme_ve_hls_alt_kaynagi(self):
        with patch("guvenlik._adres_yasakli_mi", wraps=guvenlik._adres_yasakli_mi) as politika:
            with self.assertRaises(guvenlik.GuvenlikHatasi):
                guvenlik.guvenli_ac(self.orijin + "/engelli-yonlendirme")
            self.assertTrue(politika.called)
        for negatif in ("/kontrollu-hls", "/kontrollu-mpd"):
            with self.subTest(negatif=negatif):
                self.istekler.clear()
                rapor = kaynak.kaynak_incele(self.orijin + negatif)
                self.assertEqual(rapor["durum"], "hata")
                self.assertTrue(any(yol == "/engelli-yonlendirme" for _, yol, *_ in self.istekler))

    def test_belgelenmis_saglayici_cozucu_yolu(self):
        with (patch.dict(kaynak.SAGLAYICI_COZUCULERI,
                         {"fixture.test": lambda _: [self.orijin + "/asset"]}),
              patch("sayfa_cozucu.playwright_coz") as playwright):
            rapor = kaynak.kaynak_incele(self.orijin + "/html")
        playwright.assert_not_called()
        self.assertIn("Sağlayıcı API'si", rapor.get("tur", ""))

    @unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "yt-dlp isteğe bağlı")
    def test_ytdlp_medya_bilgisi(self):
        sonuc = sayfa_cozucu.ytdlp_coz(self.orijin + "/html", 720)
        self.assertIsNotNone(sonuc)
        self.assertEqual(sonuc[0][0][0], self.orijin + "/asset")

    def test_retry_ve_dns_bir_kez(self):
        self.__class__.sayac = 0
        with patch("socket.getaddrinfo", side_effect=AssertionError("İkinci DNS çözümleme")):
            with guvenlik.guvenli_ac(self.orijin + "/gecici") as cevap:
                self.assertEqual(cevap.read(32), self.dosya[:32])
        self.assertEqual(self.__class__.sayac, 2)

    def test_panel_post_duzenleme_csrf_ve_xtream(self):
        auth = base64.b64encode(f"{server.KULLANICI}:{server.SIFRE}".encode()).decode()
        origin = f"http://127.0.0.1:{self.tv.server_port}"
        baslik = {"Authorization": "Basic " + auth, "Origin": origin}
        form = {"ad": "İlk ad", "adres": self.orijin + "/asset", "jeton": guvenlik.csrf_jetonu()}
        self.assertEqual(self._istek("/ekle")[0], 401)
        self.assertEqual(self._istek("/ekle", "POST", {**baslik, "Origin": "http://baska"},
                                     urlencode(form))[0], 403)
        self.assertEqual(self._istek("/ekle", "POST", baslik, urlencode(form))[0], 303)
        son = time.monotonic() + 10
        while time.monotonic() < son:
            satir = panel.linkleri_listele()[0]
            if satir["ipucu"] == "dogrudan" and (panel._rapor(satir) or {}).get("durum") == "tamam":
                break
            time.sleep(.05)
        self.assertEqual(satir["ipucu"], "dogrudan")
        self.assertIn("cihaz desteğine", json.loads(self._istek("/ekle/durum", baslik=baslik)[2])
                      ["linkler"][satir["ozet"]]["html"])
        with patch("panel.test_baslat") as yeniden:
            self.assertEqual(self._istek("/ekle/duzenle", "POST", baslik,
                             urlencode({**form, "h": satir["ozet"], "ad": "Yeni ad"}))[0], 303)
            yeniden.assert_called_once_with(form["adres"], "")
        kimlik = urlencode({"username": server.KULLANICI, "password": server.SIFRE})
        self.assertEqual(json.loads(self._istek("/player_api.php")[2])["user_info"]["auth"], 0)
        self.assertEqual(json.loads(self._istek(f"/player_api.php?{kimlik}")[2])["user_info"]["auth"], 1)
        liste = json.loads(self._istek(f"/player_api.php?{kimlik}&action=get_vod_streams")[2])
        self.assertEqual((liste[0]["name"], liste[0]["container_extension"]), ("Yeni ad", "mp4"))
        self.assertEqual(liste[0]["stream_id"], server.kararli_id("link:" + form["adres"], 9_000_000))
        canli = json.loads(self._istek(f"/player_api.php?{kimlik}&action=get_live_streams")[2])
        self.assertIn("/live/", canli[0]["direct_source"])
        self.assertIn(b"#EXTM3U", self._istek(f"/get.php?{kimlik}")[2])
        self.assertEqual(self._istek("/ekle/sil", "POST", baslik,
                         urlencode({**form, "h": panel.linkleri_listele()[0]["ozet"]}))[0], 303)
        self.assertFalse(panel.linkleri_listele())

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "Playwright isteğe bağlı")
    def test_chromium_dinamik_video_ve_blob(self):
        guvenlik.AYAR["playwright"] = True
        # Resolver zincirindeki Playwright kolunu gerçek Chromium ve kontrollü HTML ile çalıştır.
        with patch("sayfa_cozucu.ytdlp_coz", return_value=None):
            for yol, etiket in (("/dinamik", "Playwright / HTML5"), ("/blob", "Playwright / Blob")):
                with self.subTest(yol=yol):
                    rapor = kaynak.kaynak_incele(self.orijin + yol)
                    self.assertEqual(rapor.get("durum"), "tamam", rapor)
                    self.assertIn(etiket, rapor["tur"])
        self.assertTrue(all(cookie is None for _, _, _, cookie in self.istekler))

    @unittest.skipUnless(os.environ.get("XTREAM_ACIK_VIDEO") == "1", "Dış ağ testi isteğe bağlı")
    def test_acik_lisansli_mdn_mp4(self):
        with guvenlik.guvenli_ac(ACIK_VIDEO, {"Range": "bytes=0-127"}) as cevap:
            self.assertEqual(cevap.status, 206)
            self.assertEqual(cevap.read()[4:8], b"ftyp")
        hazir = kaynak.hazir_kaynak(ACIK_VIDEO)
        self.assertTrue(hazir["dogrudan"])
        self.assertEqual(hazir["plan"]["video"][1]["codec_name"], "h264")

        with guvenlik.guvenli_ac(ACIK_VIDEO) as cevap:
            (self.dizin / "acik.mp4").write_bytes(medya_ag.sinirli_oku(cevap, 3 * 1024 * 1024))
        if importlib.util.find_spec("playwright"):
            guvenlik.AYAR["playwright"] = True
            with patch("sayfa_cozucu.ytdlp_coz", return_value=None):
                rapor = kaynak.kaynak_incele(self.orijin + "/acik-blob")
                self.assertEqual(rapor.get("durum"), "tamam", rapor)
                self.assertIn("Playwright / Blob", rapor["tur"])
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", "acik.mp4", "-c", "copy",
                        "-hls_playlist_type", "vod", "-hls_time", "1", "acik.m3u8"],
                       cwd=self.dizin, timeout=25, check=True)
        guvenlik.AYAR["hls_vod_sarma"] = True
        yol = self._oynatma_adresi("/acik.m3u8", "m3u8")
        kod, h, veri = self._istek(yol)
        self.assertEqual((kod, h["Content-Type"]), (200, medya_ag.MIME_HLS))
        parca = [s for s in veri.decode().splitlines() if s.startswith("/hls/")][-1]
        self.assertEqual(self._istek(parca, baslik={"Range": "bytes=0-187"})[2][:1], b"\x47")


_GERCEK_DNS = guvenlik.hedef_kontrol

if __name__ == "__main__":
    unittest.main()
