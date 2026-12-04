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
import json
import signal
import socket
import sys
import time
import urllib.error

import guvenlik
import kaynak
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
BAGLANTI_DENEME = 3
BAGLANTI_ZAMAN_ASIMI = 12
YONLENDIRME_SURESI = 600
_yonlendirmeler = {}  # özgün adres -> (zaman, son adres)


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
    if not FILM_KLASORU.exists():
        return kategoriler, filmler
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
    if not LINK_DOSYASI.exists():
        return
    kat_id = str(kararli_id("kat:" + LINK_KATEGORI, 1_000_000))
    for satir in LINK_DOSYASI.read_text(encoding="utf-8-sig").splitlines():
        satir = satir.strip()
        if not satir or satir.startswith("#") or "|" not in satir:
            continue
        alanlar = [x.strip() for x in satir.split("|")]
        ad, adres = alanlar[0], alanlar[1]
        zorla = alanlar[2] if len(alanlar) > 2 else ""
        if not adres.lower().startswith(("http://", "https://")):
            continue
        mod = kaynak.mod_belirle(adres, zorla)
        if mod == "dogrudan":
            uzanti = Path(urlparse(adres).path).suffix.lower().lstrip(".") or "mp4"
            if "." + uzanti not in VIDEO_UZANTILARI:
                uzanti = "mp4"
        else:
            uzanti = "ts"  # HLS/DASH/sayfa -> ffmpeg ile MPEG-TS
        kategoriler[kat_id] = LINK_KATEGORI
        # Mod elle zorlanmışsa aynı adres ayrı bir kayıt olur (mevcut ID'ler değişmez)
        anahtar = "link:" + adres + (f"|{zorla.lower()}" if zorla else "")
        filmler[kararli_id(anahtar, 9_000_000)] = {
            "url": adres, "ad": ad or adres, "uzanti": uzanti, "mod": mod,
            "kat_id": kat_id, "eklenme": str(int(LINK_DOSYASI.stat().st_mtime)),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "EvXtream/1.0"
    protocol_version = "HTTP/1.1"

    # ---------- yardımcılar ----------
    def log_message(self, fmt, *args):
        satir = "[%s] %s - %s\n" % (
            datetime.now().strftime("%H:%M:%S"), self.client_address[0], fmt % args)
        sys.stdout.write(guvenlik.maskele(satir))
        kayit_yaz(satir)

    def istek_kaydet(self, govde=""):
        """Gelen isteği tüm başlıklarıyla dosyaya yazar (hata ayıklama için)."""
        basliklar = "".join(f"    {k}: {'***' if k.lower() == 'authorization' else v}\n"
                            for k, v in self.headers.items())
        kayit_yaz(f"\n>>> {datetime.now():%H:%M:%S} {self.client_address[0]} "
                  f"{self.command} {self.path}\n{basliklar}"
                  + (f"    [govde] {govde}\n" if govde else ""))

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
        return f"{self.taban_url()}/{tur}/{KULLANICI}/{SIFRE}/{fid}.{f['uzanti']}"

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
        uzunluk = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
        govde = self.rfile.read(uzunluk).decode("utf-8", "ignore") if uzunluk else ""
        self._post_parametreleri = parse_qs(govde)
        self.istek_kaydet(govde)
        self._kaydedildi = True
        self.do_GET()

    def do_GET(self):
        if not getattr(self, "_kaydedildi", False):
            if self._istemci_reddet():
                return
            self.istek_kaydet()
        url = urlparse(self.path)
        q = parse_qs(url.query)
        q.update(getattr(self, "_post_parametreleri", {}))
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
            return self.json_gonder({
                "info": {"name": f["ad"], "movie_image": "", "plot": "", "genre": "",
                         "releasedate": "", "duration": "", "duration_secs": 0, "rating": ""},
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
            return self.link_aktar(f)

        boyut = f["boyut"]
        bas, son = 0, boyut - 1
        aralik = self.headers.get("Range")
        if aralik and aralik.startswith("bytes="):
            a, _, b = aralik[6:].split(",")[0].partition("-")
            if a.strip():
                bas = int(a)
                if b.strip():
                    son = min(int(b), boyut - 1)
            elif b.strip():
                bas = max(0, boyut - int(b))
            if bas >= boyut:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{boyut}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {bas}-{son}/{boyut}")
        else:
            self.send_response(200)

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

    @staticmethod
    def _kaynak_ac(adres, basliklar):
        """Kaynağa bağlanır. Bağlantı hatalarında yeniden dener; HTTP hatalarını hemen iletir."""
        son_hata = None
        for deneme in range(1, BAGLANTI_DENEME + 1):
            try:
                return guvenlik.guvenli_ac(adres, basliklar, zaman_asimi=BAGLANTI_ZAMAN_ASIMI)
            except (urllib.error.HTTPError, guvenlik.GuvenlikHatasi):
                raise
            except Exception as e:  # zaman aşımı, bağlantı reddi, DNS...
                son_hata = e
                kayit_yaz(f"    ... baglanti denemesi {deneme}/{BAGLANTI_DENEME} basarisiz: {e!r}"[:300] + "\n")
                time.sleep(0.5)
        raise son_hata


    def link_aktar(self, f):
        """İnternetteki videoyu çekip televizyona düz HTTP olarak iletir (Range destekli)."""
        if f.get("mod", "dogrudan") != "dogrudan":
            return self.akis_aktar(f)
        basliklar = {
            "User-Agent": kaynak.VARSAYILAN_UA,
            **({"Range": self.headers["Range"]} if self.headers.get("Range") else {}),
        }
        # Daha önce yönlendirilen son adresi kullan (her sarmada çift bağlantı açılmasın)
        hedef = f["url"]
        onceki = _yonlendirmeler.get(f["url"])
        if onceki and time.time() - onceki[0] < YONLENDIRME_SURESI:
            hedef = onceki[1]
        try:
            try:
                cevap = self._kaynak_ac(hedef, basliklar)
            except urllib.error.HTTPError:
                if hedef == f["url"]:
                    raise
                _yonlendirmeler.pop(f["url"], None)  # önbellekteki adres eskimiş: özgün adresle dene
                cevap = self._kaynak_ac(f["url"], basliklar)
            if cevap.geturl() != f["url"]:
                _yonlendirmeler[f["url"]] = (time.time(), cevap.geturl())
        except urllib.error.HTTPError as e:
            kayit_yaz(f"    !!! link hatasi {e.code}: {f['url']}\n")
            return self.send_error(502, f"Kaynak {e.code} dondu")
        except guvenlik.GuvenlikHatasi as e:
            kayit_yaz(f"    !!! guvenlik: {e}\n")
            return self.send_error(403, "Kaynak adresine izin verilmiyor")
        except Exception as e:  # ağ hatası, zaman aşımı vb.
            kayit_yaz(f"    !!! link hatasi: {e!r}\n")
            if "CERTIFICATE_VERIFY_FAILED" in repr(e) and SSL_KAYNAGI != "certifi":
                print("  [!] https sertifika hatasi. Cozum: 'py -m pip install certifi' "
                      "calistirip sunucuyu yeniden baslatin.")
            return self.send_error(502, "Kaynaga ulasilamadi")
        with cevap:
            self.send_response(cevap.status)
            tur = cevap.headers.get("Content-Type") or MIME.get("." + f["uzanti"], "video/mp4")
            self.send_header("Content-Type", tur)
            for baslik in ("Content-Length", "Content-Range", "Accept-Ranges"):
                if cevap.headers.get(baslik):
                    self.send_header(baslik, cevap.headers[baslik])
            if not cevap.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                while True:
                    veri = cevap.read(PARCA)
                    if not veri:
                        break
                    self.wfile.write(veri)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass

    def akis_aktar(self, f):
        """HLS / DASH / web sayfası: ffmpeg ile MPEG-TS'e paketleyip canlı akıtır.
        Uzunluk bilinmez, Range desteklenmez (TV'de doğrulandı: 200 + uzunluksuz TS oynuyor)."""
        if self.command == "HEAD":
            # Sadece başlık soruluyor: kaynağa gitme, ffmpeg başlatma
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        baslangic = time.time()
        try:
            girdiler = kaynak.girdileri_hazirla(f)
            surec, ozet = kaynak.akis_baslat(f["url"], girdiler)
        except (kaynak.KaynakHatasi, guvenlik.GuvenlikHatasi) as e:
            kayit_yaz(f"    !!! kaynak: {e}\n")
            print(f"  [!] {f['ad']}: {guvenlik.maskele(str(e))}")
            return self.send_error(502, "Kaynak hazirlanamadi")
        kayit_yaz(f"    ... ffmpeg ({f['mod']}): {ozet}\n")
        try:
            ilk = kaynak.ilk_veriyi_bekle(surec)
            if not ilk:
                kayit_yaz(f"    !!! ffmpeg {time.time() - baslangic:.0f} sn icinde veri uretmedi\n")
                return self.send_error(502, "ffmpeg veri uretmedi")
            kayit_yaz(f"    ... ilk veri {time.time() - baslangic:.1f} sn\n")
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(ilk)
            while True:
                veri = surec.stdout.read(kaynak.PARCA)
                if not veri:
                    break
                self.wfile.write(veri)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass  # TV akışı kapattı
        finally:
            kaynak.akis_bitir(f["url"], surec)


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
    print(f"  yt-dlp        : {arac['yt-dlp'] or 'YOK (sayfa linkleri calismaz)'}")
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
