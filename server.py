"""
Ev içi Xtream sunucusu
----------------------
Bilgisayardaki film klasörünü, televizyondaki Xtream uygulamasına
"Filmler (VOD)" olarak sunar. Sadece Python standart kütüphanesi kullanır.

Çalıştırma:  python server.py
Ayarlar:     ayarlar.json (ilk çalıştırmada oluşturulur; bkz. guvenlik.py)

Modüller: server.py (HTTP + Xtream API + dosya/proxy), kaynak.py (kaynak tespiti ve ffmpeg),
panel.py (link paneli), guvenlik.py (ayarlar, yerel ağ, SSRF, maskeleme, CSRF)
"""

import hashlib
import http.client
import json
import bisect
import re
import secrets
import signal
import socket
import sys
import time
import urllib.error

import guvenlik
import kaynak
import medya_ag
import panel
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# ---------------- AYARLAR (ayarlar.json) ----------------
AYAR = guvenlik.AYAR
KULLANICI = AYAR["kullanici"]
SIFRE = AYAR["sifre"]
PORT = int(AYAR["port"])          # 80 = adreste port yazmaya gerek yok. Doluysa yedek port denenir.
YEDEK_PORT = int(AYAR["yedek_port"])
FILM_KLASORU = (Path(AYAR["film_klasoru"]) if AYAR["film_klasoru"]
                else Path(__file__).resolve().parent.parent / "Filmler")
# ---------------------------------------------------------

VIDEO_UZANTILARI = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".webm", ".wmv", ".flv", ".mpg", ".mpeg"}
MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo", ".mov": "video/quicktime", ".ts": "video/mp2t",
    ".webm": "video/webm", ".wmv": "video/x-ms-wmv", ".flv": "video/x-flv",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
}
KOK_KATEGORI = "Filmler"
PARCA = 1024 * 1024  # 1 MB


KAYIT_DOSYASI = Path(__file__).resolve().parent / "istekler.log"
LINK_DOSYASI = Path(__file__).resolve().parent / "linkler.txt"
LINK_KATEGORI = "Linkler"

SSL_KAYNAGI = guvenlik.SSL_KAYNAGI
_hls_oturumlari = kaynak._Onbellek(6 * 3600, 16)
# Doğrudan proxy: yönlendirmenin son adresi (archive.org gibi). Her sarma (Range isteği) yeni bir
# bağlantı demek; son adresi hatırlamak, sarma başına bağlantı sayısını ikiden bire indirir.
_yonlendirmeler = kaynak._Onbellek(600, 256)
DOGRUDAN_ZAMAN_ASIMI = 12   # saniye, deneme başına
DOGRUDAN_DENEME = 3         # kopan bağlantılarda (TV'de archive.org ile görüldü) yeniden deneme
_BAGLANTI_KESILDI = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)


def kayit_yaz(metin):
    """Log dosyasına yazar; şifre ve token'lar maskelenir."""
    try:
        with open(KAYIT_DOSYASI, "a", encoding="utf-8") as f:
            f.write(guvenlik.maskele(metin))
    except OSError:
        pass


kaynak.kayit_baglan(kayit_yaz)
panel.ayarla(LINK_DOSYASI, KULLANICI, SIFRE)


def yerel_ip():
    """Bilgisayarın ev ağındaki IP adresini bulur (internete paket göndermez)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.1.1", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def kararli_id(metin, mod=2_000_000_000):
    """Dosya yolundan her seferinde aynı çıkan sayısal bir ID üretir."""
    return int(hashlib.md5(metin.encode("utf-8")).hexdigest()[:8], 16) % mod + 1


def tara():
    """Film klasörünü tarar. Alt klasörler kategori olur."""
    kategoriler = {}
    filmler = {}
    for yol in sorted(FILM_KLASORU.rglob("*")):
        if not yol.is_file() or yol.suffix.lower() not in VIDEO_UZANTILARI:
            continue
        goreli = yol.relative_to(FILM_KLASORU)
        kat_adi = goreli.parts[0] if len(goreli.parts) > 1 else KOK_KATEGORI
        kat_id = str(kararli_id("kat:" + kat_adi, 1_000_000))
        kategoriler[kat_id] = kat_adi
        film_id = kararli_id(goreli.as_posix(), 9_000_000)
        st = yol.stat()
        filmler[film_id] = {
            "yol": yol,
            "ad": yol.stem,
            "uzanti": yol.suffix.lower().lstrip("."),
            "kat_id": kat_id,
            "eklenme": str(int(st.st_mtime)),
            "boyut": st.st_size,
        }
    linkleri_ekle(kategoriler, filmler)
    return kategoriler, filmler


def linkleri_ekle(kategoriler, filmler):
    """linkler.txt içindeki 'Ad | adres' satırlarını listeye ekler."""
    try:
        degistirme_zamani = str(int(LINK_DOSYASI.stat().st_mtime))
    except FileNotFoundError:
        return
    kat_id = str(kararli_id("kat:" + LINK_KATEGORI, 1_000_000))
    for l in panel.linkleri_listele():
        ad, adres, zorla, mod = l["ad"], l["adres"], l["zorla"], l["mod"]
        analiz = kaynak.hazir_onbellekten(adres, zorla)
        if analiz:
            mod = analiz["mod"]
        vod = AYAR["hls_vod_sarma"] and (bool(analiz["vod_adresi"]) if analiz else l["ipucu"] == "hls")
        if vod:
            uzanti = "m3u8"
        elif mod == "dogrudan":
            uzanti = "ts" if urlparse(adres).path.lower().endswith(".ts") or (
                analiz and analiz["tur_kodu"] == "ts") else "mp4"
        else:
            uzanti = "ts"
        kategoriler[kat_id] = LINK_KATEGORI
        anahtar = "link:" + adres + (f"|{zorla}" if zorla else "")
        filmler[kararli_id(anahtar, 9_000_000)] = {
            "url": adres, "ad": ad or adres, "uzanti": uzanti, "mod": mod, "zorla": zorla,
            "kat_id": kat_id, "eklenme": degistirme_zamani,
            "sure_sn": analiz["plan"]["sure_sn"] if analiz and (vod or analiz.get("ts_birlesik")) else None,
        }


def _baslangic_dilimi(parcalar, baslangic):
    """Başlangıç saniyesini içeren parçadan itibaren listeyi döndürür. (dilim, ilk_parca_no)"""
    if baslangic <= 0:
        return parcalar, 0
    gecen = 0.0
    for i, parca in enumerate(parcalar):
        if gecen + parca[3] > baslangic:
            return parcalar[i:], i
        gecen += parca[3]
    return parcalar[-1:], len(parcalar) - 1  # süreden uzunsa son parça


def _bayt_araligi(aralik, boyut):
    """Tek bayt aralığı. Bozuk/çoklu aralık yok sayılır, geçerli ama boş aralık 416 olur."""
    eslesme = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", (aralik or "").strip(), re.I)
    if not eslesme or not any(eslesme.groups()):
        return 200, 0, boyut - 1
    a, b = eslesme.groups()
    if a and b and int(b) < int(a):
        return 200, 0, boyut - 1
    if a:
        bas, son = int(a), min(int(b), boyut - 1) if b else boyut - 1
    else:
        bas, son = max(0, boyut - int(b)), boyut - 1
    return (206 if bas <= son else 416), bas, son


class Handler(BaseHTTPRequestHandler):
    server_version = "EvXtream/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- yardımcılar ----------
    def log_message(self, fmt, *args):
        satir = "[%s] %s - %s\n" % (
            datetime.now().strftime("%H:%M:%S"), self.client_address[0], fmt % args)
        sys.stdout.write(guvenlik.maskele(satir))
        kayit_yaz(satir)

    def istek_kaydet(self):
        """Gelen isteği tüm başlıklarıyla dosyaya yazar (hata ayıklama için)."""
        basliklar = "".join(f"    {k}: {'***' if k.lower() == 'authorization' else v}\n"
                            for k, v in self.headers.items())
        kayit_yaz(f"\n>>> {datetime.now():%H:%M:%S} {self.client_address[0]} "
                  f"{self.command} {self.path}\n{basliklar}")

    def json_gonder(self, veri, kod=200):
        govde = json.dumps(veri, ensure_ascii=False).encode("utf-8")
        kayit_yaz(f"    <<< {kod} {govde[:400].decode('utf-8', 'ignore')}\n")
        self.send_response(kod)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(govde)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(govde)

    def metin_gonder(self, metin, tur="text/plain; charset=utf-8", kod=200):
        govde = metin.encode("utf-8")
        self.send_response(kod)
        self.send_header("Content-Type", tur)
        self.send_header("Content-Length", str(len(govde)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(govde)

    def taban_url(self):
        host = self.headers.get("Host") or f"{yerel_ip()}:{PORT}"
        return f"http://{host}"

    def film_url(self, tur, fid, f):
        uzanti = "ts" if tur == "live" and f["uzanti"] == "m3u8" else f["uzanti"]
        return f"{self.taban_url()}/{tur}/{KULLANICI}/{SIFRE}/{fid}.{uzanti}"

    def yetkili(self, k, s):
        return k == KULLANICI and s == SIFRE

    # ---------- yönlendirme ----------
    def _istemci_reddet(self):
        """Yalnızca yerel ağdan gelen bağlantılara hizmet ver."""
        if guvenlik.istemci_izinli(self.client_address[0]):
            return False
        kayit_yaz(f"    !!! yerel ag disindan istek reddedildi: {self.client_address[0]}\n")
        self.send_error(403, "Yalnizca yerel ag")
        return True

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if self._istemci_reddet():
            return
        # Bazı uygulamalar giriş bilgilerini POST ile gönderir
        try:
            uzunluk = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            uzunluk = -1
        if not 0 <= uzunluk <= 64 * 1024:
            self.close_connection = True
            return self.send_error(400 if uzunluk < 0 else 413)
        govde = self.rfile.read(uzunluk).decode("utf-8", "ignore") if uzunluk else ""
        self._istegi_isle(parse_qs(govde))

    def do_GET(self):
        if not self._istemci_reddet():
            self._istegi_isle()

    def _istegi_isle(self, post=None):
        self.istek_kaydet()
        url = urlparse(self.path)
        q = parse_qs(url.query)
        q.update(post or {})
        p = lambda ad: (q.get(ad) or [""])[0]
        yol = url.path.rstrip("/") or "/"

        if panel.isle(self, yol, p):
            return
        if yol in ("/player_api.php", "/panel_api.php"):
            return self.player_api(p)
        if yol == "/get.php":
            return self.m3u(p)
        if yol == "/xmltv.php":
            return self.metin_gonder('<?xml version="1.0" encoding="UTF-8"?><tv></tv>',
                                     "application/xml; charset=utf-8")
        if yol.startswith("/hls/"):
            return self.hls_parca(yol)
        if yol.startswith(("/movie/", "/live/")) or yol.count("/") == 3:
            return self.film_gonder(yol)
        if yol in ("/test-akis", "/test-akis.ts"):
            return self.test_akis()
        if yol == "/":
            # Telefondan sadece IP'yi açmak panele götürsün
            self.send_response(302)
            self.send_header("Location", "/ekle")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    # ---------- Xtream API ----------
    def player_api(self, p):
        if not self.yetkili(p("username"), p("password")):
            return self.json_gonder({"user_info": {"auth": 0}})

        eylem = p("action")
        kategoriler, filmler = tara()

        if eylem == "":
            host = self.headers.get("Host") or f"{yerel_ip()}:{PORT}"
            ip, _, port = host.partition(":")
            port = port or str(PORT)
            simdi = int(time.time())
            return self.json_gonder({
                "user_info": {
                    "username": KULLANICI, "password": SIFRE, "message": "",
                    "auth": 1, "status": "Active", "exp_date": str(simdi + 10 * 365 * 86400),
                    "is_trial": "0", "active_cons": "0", "created_at": str(simdi - 86400),
                    "max_connections": "5",
                    "allowed_output_formats": ["m3u8", "ts", "rtmp"],
                },
                "server_info": {
                    "url": ip, "port": str(port), "https_port": "443",
                    "server_protocol": "http", "rtmp_port": "1935",
                    "timezone": "Europe/Istanbul", "timestamp_now": simdi,
                    "time_now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
            })

        if eylem == "get_vod_categories":
            return self.json_gonder([
                {"category_id": kid, "category_name": ad, "parent_id": 0}
                for kid, ad in sorted(kategoriler.items(), key=lambda x: x[1].lower())
            ])

        if eylem == "get_vod_streams":
            istenen = p("category_id")
            liste = []
            for i, (fid, f) in enumerate(sorted(filmler.items(), key=lambda x: x[1]["ad"].lower()), 1):
                if istenen and istenen != f["kat_id"]:
                    continue
                liste.append({
                    "num": i, "name": f["ad"], "stream_type": "movie", "stream_id": fid,
                    "stream_icon": "", "rating": "", "rating_5based": 0,
                    "added": f["eklenme"], "category_id": f["kat_id"],
                    "container_extension": f["uzanti"], "custom_sid": "",
                    "direct_source": self.film_url("movie", fid, f),
                })
            return self.json_gonder(liste)

        if eylem == "get_vod_info":
            try:
                f = filmler.get(int(p("vod_id")))
            except ValueError:
                f = None
            if not f:
                return self.json_gonder({"info": [], "movie_data": []})
            sure = int(f.get("sure_sn") or 0)
            return self.json_gonder({
                "info": {"name": f["ad"], "movie_image": "", "plot": "", "genre": "",
                         "releasedate": "", "duration": panel._sure_metni(sure), "duration_secs": sure, "rating": ""},
                "movie_data": {"stream_id": int(p("vod_id")), "name": f["ad"], "added": f["eklenme"],
                               "category_id": f["kat_id"], "container_extension": f["uzanti"]},
            })

        if eylem == "get_live_categories":
            return self.json_gonder([
                {"category_id": kid, "category_name": ad, "parent_id": 0}
                for kid, ad in sorted(kategoriler.items(), key=lambda x: x[1].lower())
            ])

        if eylem == "get_live_streams":
            istenen = p("category_id")
            liste = []
            for i, (fid, f) in enumerate(sorted(filmler.items(), key=lambda x: x[1]["ad"].lower()), 1):
                if istenen and istenen != f["kat_id"]:
                    continue
                liste.append({
                    "num": i, "name": f["ad"], "stream_type": "live", "stream_id": fid,
                    "stream_icon": "", "epg_channel_id": None, "added": f["eklenme"],
                    "category_id": f["kat_id"], "custom_sid": "", "tv_archive": 0,
                    "direct_source": self.film_url("live", fid, f), "tv_archive_duration": 0,
                })
            return self.json_gonder(liste)

        # Dizi yok: boş liste dön
        if eylem in ("get_series_categories",
                     "get_series", "get_short_epg", "get_simple_data_table"):
            return self.json_gonder([] if eylem != "get_short_epg" else {"epg_listings": []})
        if eylem == "get_series_info":
            return self.json_gonder({"seasons": [], "info": {}, "episodes": {}})

        return self.json_gonder([])

    def m3u(self, p):
        if not self.yetkili(p("username"), p("password")):
            return self.send_error(401)
        kategoriler, filmler = tara()
        satirlar = ["#EXTM3U"]
        for fid, f in sorted(filmler.items(), key=lambda x: x[1]["ad"].lower()):
            satirlar.append(f'#EXTINF:-1 group-title="{kategoriler[f["kat_id"]]}",{f["ad"]}')
            satirlar.append(f'{self.taban_url()}/movie/{KULLANICI}/{SIFRE}/{fid}.{f["uzanti"]}')
        self.metin_gonder("\n".join(satirlar) + "\n", "audio/x-mpegurl; charset=utf-8")

    # ---------- dosya akışı (ileri/geri sarma destekli) ----------
    def film_gonder(self, yol):
        parcalar = [x for x in unquote(yol).split("/") if x]  # [movie|live]/user/pass/123.mp4
        if parcalar and parcalar[0] in ("movie", "live"):
            parcalar = parcalar[1:]
        if len(parcalar) != 3 or not self.yetkili(parcalar[0], parcalar[1]):
            return self.send_error(401)
        try:
            fid = int(parcalar[2].split(".")[0])
        except ValueError:
            return self.send_error(404)
        _, filmler = tara()
        f = filmler.get(fid)
        if not f:
            return self.send_error(404)
        if "url" in f:
            vod = yol.startswith("/movie/") and yol.lower().endswith(".m3u8")
            return self.link_aktar(f, vod, film=yol.startswith("/movie/"))

        boyut = f["boyut"]
        aralik = self.headers.get("Range") if self.command == "GET" else None
        durum, bas, son = _bayt_araligi(aralik, boyut)
        self.send_response(durum)
        if durum == 416:
            self.send_header("Content-Range", f"bytes */{boyut}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if durum == 206:
            self.send_header("Content-Range", f"bytes {bas}-{son}/{boyut}")
        uzunluk = son - bas + 1
        self.send_header("Content-Type", MIME.get("." + f["uzanti"], "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(uzunluk))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(f["yol"], "rb") as dosya:
                dosya.seek(bas)
                kalan = uzunluk
                while kalan > 0:
                    veri = dosya.read(min(PARCA, kalan))
                    if not veri:
                        break
                    self.wfile.write(veri)
                    kalan -= len(veri)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass  # Televizyon akışı kesti (geri sarma, kapatma vb.) - normal

    def test_akis(self):
        """PoC: TS dosyasını Content-Length/Range olmadan gönderir (FFmpeg canlı çıktısını taklit eder)."""
        dosya_yolu = FILM_KLASORU / "TS Uyumluluk Testi.ts"
        if not dosya_yolu.exists():
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command == "HEAD":
            return
        try:
            with open(dosya_yolu, "rb") as d:
                while True:
                    veri = d.read(188 * 1024)
                    if not veri:
                        break
                    self.wfile.write(veri)
                    time.sleep(0.05)  # yayını kabaca gerçek zamana yaklaştır
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def _medya_basliklari(self, kod, tur, basliklar=()):
        self.send_response(kod)
        self.send_header("Content-Type", tur)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        for k, v in basliklar:
            self.send_header(k, v)
        self.end_headers()

    def _uzak_medya(self, adres, basliklar, tur):
        basliklar = dict(basliklar)
        if self.command == "GET":
            for baslik in ("Range", "If-Range"):
                if self.headers.get(baslik):
                    basliklar[baslik] = self.headers[baslik]
        metod = "HEAD" if self.command == "HEAD" else "GET"
        hedef = _yonlendirmeler.al(adres) or adres
        try:
            try:
                cevap = guvenlik.guvenli_ac(hedef, basliklar, DOGRUDAN_ZAMAN_ASIMI, metod=metod,
                                            deneme=DOGRUDAN_DENEME)
            except (urllib.error.HTTPError, OSError, http.client.HTTPException) as e:
                if hedef == adres:
                    raise
                if isinstance(e, urllib.error.HTTPError):
                    e.close()
                _yonlendirmeler.sil(adres)  # önbellekteki son adres eskimiş: özgün adresle dene
                cevap = guvenlik.guvenli_ac(adres, basliklar, DOGRUDAN_ZAMAN_ASIMI, metod=metod,
                                            deneme=DOGRUDAN_DENEME)
            if cevap.geturl() != adres:
                _yonlendirmeler.koy(adres, cevap.geturl())
        except urllib.error.HTTPError as e:
            with e:
                if e.code == 416:
                    basliklar = [("Content-Length", "0")]
                    if aralik := e.headers.get("Content-Range"):
                        basliklar.append(("Content-Range", aralik))
                    return self._medya_basliklari(416, tur, basliklar)
                if self.command == "HEAD" and e.code in (405, 501):
                    return self._medya_basliklari(200, tur)
                raise
        with cevap:
            basliklar = [(k, cevap.headers[k]) for k in ("Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified")
                         if k in cevap.headers]
            if self.command != "HEAD" and "Content-Length" not in cevap.headers:
                basliklar.append(("Connection", "close"))
                self.close_connection = True
            self._medya_basliklari(cevap.status, tur, basliklar)
            if self.command != "HEAD":
                try:
                    medya_ag.kopyala(cevap, self.wfile)
                except (OSError, http.client.HTTPException):
                    self.close_connection = True

    def link_aktar(self, f, vod=False, film=False):
        zorla = f.get("zorla", "")
        try:
            if self.command == "HEAD":
                ozet = kaynak.hazir_onbellekten(f["url"], zorla)
                if vod and AYAR["hls_vod_sarma"] and (ozet is None or ozet["vod_adresi"]):
                    return self._medya_basliklari(200, medya_ag.MIME_HLS)
                if film and ozet and not vod and (parcalar := kaynak._ts_onbellek.al(ozet.get("ts_birlesik") or "")):
                    parcalar, _ = _baslangic_dilimi(parcalar, kaynak.baslangic_al(f["url"]))
                    return self._medya_basliklari(200, "video/mp2t", [
                        ("Content-Length", str(sum(p[2] for p in parcalar))), ("Accept-Ranges", "bytes")])
                dogrudan = ozet["dogrudan"] if ozet else f["mod"] == "dogrudan"
                if dogrudan:
                    tur = ozet["tur_kodu"] if ozet else f["uzanti"]
                    return self._uzak_medya(f["url"], kaynak.BASLIKLAR, MIME.get("." + tur, "video/mp4"))
                return self._medya_basliklari(200, "video/mp2t")
            hazir = kaynak.hazir_kaynak(f["url"], zorla)
            if vod and hazir["vod_adresi"] and self._hls_vod(hazir):
                return
            # Filmler: sonlu HLS'i boyutu belli tek TS dosyası olarak sun (TV'de Range ile sarma)
            if film and not vod and hazir.get("ts_birlesik") and self._ts_birlesik(f, hazir):
                return
            if hazir["dogrudan"]:
                return self._uzak_medya(f["url"], kaynak.BASLIKLAR, MIME["." + hazir["tur_kodu"]])
            return self.akis_aktar(f, hazir)
        except _BAGLANTI_KESILDI:
            self.close_connection = True
        except kaynak.BEKLENEN_HATALAR as e:
            kayit_yaz(f"    !!! kaynak: {kaynak.anlasilir_hata(e)}\n")
            return self.send_error(403 if isinstance(e, guvenlik.GuvenlikHatasi) else 502, "Kaynak hazirlanamadi")

    def _ts_birlesik(self, f, hazir):
        """HLS parçalarını uç uca ekleyip tek bir MPEG-TS dosyası gibi sunar.
        TV'nin Range isteği (bayt konumu) ilgili parçaya ve parça içi konuma çevrilir.
        Liste uygun değilse False döner; çağıran FFmpeg akışına geçer."""
        try:
            parcalar = kaynak.ts_parcalari_al(hazir)
        except kaynak.BEKLENEN_HATALAR as e:
            kayit_yaz(f"    ... ts birlestirme kullanilamadi: {kaynak.anlasilir_hata(e)}\n")
            return False
        if not parcalar:
            return False
        baslangic = kaynak.baslangic_al(f["url"])
        parcalar, ilk_no = _baslangic_dilimi(parcalar, baslangic)
        if baslangic and self.headers.get("Range", "bytes=0-").startswith("bytes=0-"):
            kayit_yaz(f"    ... baslangic {panel._sure_metni(baslangic)} -> parca {ilk_no + 1}\n")
        baslangiclar, toplam = [], 0
        for _, _, uzunluk, _ in parcalar:
            baslangiclar.append(toplam)
            toplam += uzunluk
        durum, bas, son = _bayt_araligi(self.headers.get("Range"), toplam)
        if durum == 416:
            self._medya_basliklari(416, "video/mp2t", [("Content-Range", f"bytes */{toplam}"),
                                                       ("Content-Length", "0")])
            return True
        basliklar = [("Content-Length", str(son - bas + 1)), ("Accept-Ranges", "bytes")]
        if durum == 206:
            basliklar.append(("Content-Range", f"bytes {bas}-{son}/{toplam}"))
        i = bisect.bisect_right(baslangiclar, bas) - 1
        kayit_yaz(f"    ... ts birlestirme: {len(parcalar)} parca, {toplam / 1048576:.0f} MB, "
                  f"bayt {bas} -> parca {i + 1}\n")
        self._medya_basliklari(durum, "video/mp2t", basliklar)
        try:
            self._ts_parcalari_gonder(parcalar, baslangiclar, i, bas, son, hazir["girdiler"][0][1])
        except _BAGLANTI_KESILDI:
            self.close_connection = True
        except kaynak.BEKLENEN_HATALAR as e:
            # Başlıklar gönderildi: hata yanıtı verilemez, bağlantıyı kesmek tek doğru yol
            kayit_yaz(f"    !!! ts birlestirme: {kaynak.anlasilir_hata(e)}\n")
            self.close_connection = True
        return True

    def _ts_parcalari_gonder(self, parcalar, baslangiclar, i, bas, son, istek_basliklari):
        konum = bas
        while konum <= son and i < len(parcalar):
            adres, ofset, uzunluk, _ = parcalar[i]
            parca_bas = konum - baslangiclar[i]
            parca_son = min(son - baslangiclar[i], uzunluk - 1)
            istenen = parca_son - parca_bas + 1
            with guvenlik.guvenli_ac(adres, {**istek_basliklari,
                                             "Range": f"bytes={ofset + parca_bas}-{ofset + parca_son}"}) as cevap:
                if cevap.status != 206:  # kaynak Range'i yok saydı: baştan okuyup atla
                    atla = ofset + parca_bas
                    while atla > 0 and (veri := cevap.read(min(atla, 1 << 20))):
                        atla -= len(veri)
                kalan = istenen
                while kalan > 0 and (veri := cevap.read(min(kalan, 64 * 1024))):
                    self.wfile.write(veri)
                    kalan -= len(veri)
            if kalan > 0:  # parça beklenenden kısa: bildirilen uzunluk tutmaz, bağlantıyı kes
                kayit_yaz(f"    !!! ts birlestirme: parca {i + 1} beklenenden kisa\n")
                self.close_connection = True
                return
            konum += istenen
            i += 1

    def _hls_vod(self, hazir):
        basliklar = hazir["girdiler"][0][1]
        with guvenlik.guvenli_ac(hazir["vod_adresi"], basliklar) as cevap:
            veri = medya_ag.sinirli_oku(cevap, medya_ag.MANIFEST_SINIRI)
            adres = cevap.geturl()
        if "#EXT-X-ENDLIST" not in (s.strip() for s in medya_ag.hls_satirlari(veri)):
            return False
        jeton, parcalar, yerel_adresler = secrets.token_urlsafe(18), [], {}

        def yerellestir(url):
            if url in yerel_adresler:
                return yerel_adresler[url]
            if len(parcalar) >= 4096:
                raise kaynak.KaynakHatasi("HLS VOD parça sayısı sınırı aşıldı.")
            uzanti = Path(urlparse(url).path).suffix.lower()
            if uzanti not in (".ts", ".m4s", ".mp4", ".aac", ".vtt"):
                uzanti = ".bin"
            parcalar.append((url, uzanti))
            yerel_adres = f"/hls/{jeton}/{len(parcalar) - 1}{uzanti}"
            yerel_adresler[url] = yerel_adres
            return yerel_adres

        try:
            veri = medya_ag.hls_yaz(veri, adres, yerellestir, vod=True)
        except kaynak.KaynakHatasi as e:
            kayit_yaz(f"    ... {e} MPEG-TS kullanılacak.\n")
            return False
        _hls_oturumlari.koy(jeton, (self.client_address[0], parcalar, basliklar))
        self._medya_basliklari(200, medya_ag.MIME_HLS,
                              [("Content-Length", str(len(veri))), ("Cache-Control", "no-store")])
        self.wfile.write(veri)
        return True

    def hls_parca(self, yol):
        eslesme = re.fullmatch(r"/hls/([A-Za-z0-9_-]{24})/([0-9]{1,4})(\.[a-z0-9]+)", yol)
        if not eslesme or self.command not in ("GET", "HEAD"):
            return self.send_error(404)
        oturum = _hls_oturumlari.al(eslesme[1])
        i = int(eslesme[2])
        if (not oturum or oturum[0] != self.client_address[0] or i >= len(oturum[1])
                or oturum[1][i][1] != eslesme[3]):
            return self.send_error(404)
        _, parcalar, basliklar = oturum
        adres, uzanti = parcalar[i]
        try:
            self._uzak_medya(adres, basliklar, MIME.get(uzanti, "application/octet-stream"))
        except _BAGLANTI_KESILDI:
            self.close_connection = True
        except kaynak.BEKLENEN_HATALAR as e:
            kayit_yaz(f"    !!! HLS parçası: {kaynak.anlasilir_hata(e)}\n")
            self.send_error(403 if isinstance(e, guvenlik.GuvenlikHatasi) else 502)

    def akis_aktar(self, f, hazir):
        """NSPlayer için uzunluğu bilinmeyen MPEG-TS akışı."""
        anahtar = (self.client_address[0], f["url"])
        baslangic = kaynak.baslangic_al(f["url"])
        with kaynak.akis_oturumu(anahtar, hazir, baslangic) as (surec, ozet):
            kayit_yaz(f"    ... ffmpeg: {ozet}" + (f", baslangic {panel._sure_metni(baslangic)}" if baslangic else "") + "\n")
            ilk = kaynak.ilk_veriyi_bekle(surec)
            if not ilk:
                return self.send_error(502, "ffmpeg veri uretmedi")
            self.close_connection = True
            self.connection.settimeout(25)
            self._medya_basliklari(200, "video/mp2t", [("Connection", "close")])
            try:
                self.wfile.write(ilk)
                while veri := surec.stdout.read(kaynak.PARCA):
                    self.wfile.write(veri)
            except (ConnectionError, TimeoutError):
                pass


class Sunucu(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        hata = sys.exc_info()[1]
        if isinstance(hata, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return  # TV bağlantıyı kapattı - normal
        super().handle_error(request, client_address)


def main():
    global PORT
    FILM_KLASORU.mkdir(parents=True, exist_ok=True)
    try:
        sunucu = Sunucu(("0.0.0.0", PORT), Handler)
    except OSError:
        print(f"  Port {PORT} kullanimda, {YEDEK_PORT} deneniyor...")
        PORT = YEDEK_PORT
        sunucu = Sunucu(("0.0.0.0", PORT), Handler)
    ip = yerel_ip()
    _, filmler = tara()
    adres = f"http://{ip}" if PORT == 80 else f"http://{ip}:{PORT}"
    print("=" * 52)
    print("  Ev Xtream sunucusu calisiyor")
    print("=" * 52)
    print(f"  Sunucu adresi : {adres}")
    if PORT == 80:
        print(f"  (TV'de sadece {ip} yazmak da yeterli olabilir)")
    print(f"  Kullanici adi : {KULLANICI}")
    print(f"  Sifre         : {'*' * len(SIFRE)}  (ayarlar.json)")
    print(f"  Film klasoru  : {FILM_KLASORU}")
    print(f"  Bulunan film  : {len(filmler)}")
    print(f"  Link paneli   : {adres}/ekle  (telefondan)")
    print(f"  https sertif. : {SSL_KAYNAGI}")
    arac = kaynak.araclar()
    print(f"  ffmpeg        : {'var' if arac['ffmpeg'] else 'YOK (HLS/DASH/sayfa calismaz)'}")
    print(f"  yt-dlp        : {arac['yt-dlp'] or 'yok'}")
    if AYAR["playwright"]:
        print(f"  Playwright    : {'var' if arac['playwright'] else 'kurulu degil'}")
    if SIFRE in ("1234", "") or len(SIFRE) < 6:
        print("  [!] Sifre zayif. ayarlar.json'da degistirip TV'deki Xtream girisini guncelleyin.")
    print("=" * 52)
    kayit_yaz(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} sunucu basladi: {adres} =====\n")
    print("  Kapatmak icin bu pencerede Ctrl+C")
    print()

    def _durdur(*_):
        raise KeyboardInterrupt
    for ad in ("SIGTERM", "SIGBREAK"):  # servis yöneticisi / Ctrl+Break ile de temiz kapan
        if hasattr(signal, ad):
            signal.signal(getattr(signal, ad), _durdur)
    try:
        sunucu.serve_forever()
    except KeyboardInterrupt:
        print("\nSunucu kapatildi.")
    finally:
        kaynak.hepsini_kapat()
        sunucu.server_close()


if __name__ == "__main__":
    main()
