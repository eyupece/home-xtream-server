"""
Kaynak katmanı
--------------
linkler.txt'deki bir bağlantıyı televizyonun oynatabileceği bir akışa çevirir.

Üç mod:
  dogrudan : MP4/TS gibi doğrudan dosya  -> server.py'deki Range'li proxy (değişmedi)
  akis     : HLS (.m3u8) / DASH (.mpd)  -> ffmpeg ile MPEG-TS'e paketlenip borudan akar
  sayfa    : video içeren web sayfası    -> yt-dlp gerçek adresi bulur, sonra 'akis' gibi

Doğrulanmış TV uyumluluğu (Next, NSPlayer/9.0): MPEG-TS + H.264 Main + AAC stereo,
uzunluğu bilinmeyen HTTP akışı. Bu yüzden:
  - video H.264 ise kopyalanır (yeniden kodlama yok), değilse libx264'e çevrilir
  - ses AAC stereo ise kopyalanır, değilse AAC stereo'ya çevrilir (ucuz)
DRM'li ya da erişim korumalı kaynaklar aşılmaya çalışılmaz; hata olarak bildirilir.
"""

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

DOGRUDAN_UZANTILAR = {".mp4", ".m4v", ".mov", ".ts", ".mkv", ".avi", ".webm", ".mpg", ".mpeg"}
AKIS_UZANTILAR = {".m3u8", ".mpd"}
MODLAR = {"dogrudan", "akis", "sayfa"}

MAKS_YUKSEKLIK = 1080          # daha yüksek çözünürlüklü varyantlar seçilmez
COZUM_ONBELLEK_SN = 120        # yt-dlp sonuçları (imzalı adresler kısa ömürlü olabilir)
PROBE_ONBELLEK_SN = 600
PROBE_ZAMAN_ASIMI = 30
PARCA = 188 * 512              # TS paket boyutunun katı

_WIN = os.name == "nt"
_GIZLI_PENCERE = subprocess.CREATE_NO_WINDOW if _WIN else 0

_kayit = print  # server.py kendi kayıt fonksiyonunu bağlar


def kayit_baglan(fonksiyon):
    global _kayit
    _kayit = fonksiyon


# ---------------------------------------------------------------- sınıflandırma
def mod_belirle(adres, zorla=""):
    """Bağlantının hangi yoldan işleneceğini belirler. 'zorla' linkler.txt'deki 3. alan."""
    zorla = (zorla or "").strip().lower()
    if zorla in MODLAR:
        return zorla
    yol = urlparse(adres).path.lower()
    uzanti = Path(yol).suffix
    if uzanti in AKIS_UZANTILAR or ".m3u8" in adres.lower():
        return "akis"
    if uzanti in DOGRUDAN_UZANTILAR:
        return "dogrudan"
    return "sayfa"


def araclar():
    """Kurulu araçları döndürür (başlangıçta ekrana yazmak için)."""
    try:
        import yt_dlp  # noqa: F401
        ytdlp = yt_dlp.version.__version__
    except Exception:
        ytdlp = None
    return {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe"), "yt-dlp": ytdlp}


# ---------------------------------------------------------------- önbellek
class _Onbellek:
    def __init__(self, sure):
        self.sure, self.veri, self.kilit = sure, {}, threading.Lock()

    def al(self, anahtar):
        with self.kilit:
            kayit = self.veri.get(anahtar)
            if kayit and time.time() - kayit[0] < self.sure:
                return kayit[1]
        return None

    def koy(self, anahtar, deger):
        with self.kilit:
            self.veri[anahtar] = (time.time(), deger)


_cozum_onbellek = _Onbellek(COZUM_ONBELLEK_SN)
_probe_onbellek = _Onbellek(PROBE_ONBELLEK_SN)


class KaynakHatasi(Exception):
    pass


# ---------------------------------------------------------------- sayfa çözümleme (yt-dlp)
def sayfa_coz(adres):
    """Web sayfasından oynatılabilir adres(ler)i ve gerekli HTTP başlıklarını bulur.
    Dönüş: [(url, basliklar), ...]  (1 eleman: birleşik akış, 2 eleman: video + ses)"""
    onbellekte = _cozum_onbellek.al(adres)
    if onbellekte:
        return onbellekte
    try:
        import yt_dlp
    except ImportError:
        raise KaynakHatasi("yt-dlp kurulu degil: py -m pip install -U \"yt-dlp[default]\"")

    secenekler = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        # Önce TV'nin doğrudan oynattığı H.264'ü, sonra herhangi bir şeyi seç
        "format": (f"b[vcodec^=avc1][height<={MAKS_YUKSEKLIK}]"
                   f"/bv*[vcodec^=avc1][height<={MAKS_YUKSEKLIK}]+ba"
                   f"/b[height<={MAKS_YUKSEKLIK}]/bv*[height<={MAKS_YUKSEKLIK}]+ba/b"),
    }
    try:
        with yt_dlp.YoutubeDL(secenekler) as ydl:
            bilgi = ydl.extract_info(adres, download=False)
    except Exception as e:
        raise KaynakHatasi(f"yt-dlp sayfayi cozemedi: {str(e)[:300]}")
    if bilgi.get("_type") == "playlist":
        girdiler = [g for g in (bilgi.get("entries") or []) if g]
        if not girdiler:
            raise KaynakHatasi("Sayfada oynatilabilir video bulunamadi")
        bilgi = girdiler[0]

    if bilgi.get("_has_drm") or any(f.get("has_drm") for f in bilgi.get("requested_formats") or []):
        raise KaynakHatasi("Kaynak DRM korumali; aktarilmaz")

    parcalar = bilgi.get("requested_formats") or [bilgi]
    sonuc = []
    for p in parcalar:
        if not p.get("url"):
            raise KaynakHatasi("yt-dlp adres dondurmedi")
        sonuc.append((p["url"], dict(p.get("http_headers") or bilgi.get("http_headers") or {})))
    _kayit(f"    ... yt-dlp: {bilgi.get('extractor_key')} / format {bilgi.get('format_id')}\n")
    _cozum_onbellek.koy(adres, sonuc)
    return sonuc


# ---------------------------------------------------------------- ffprobe
def _baslik_argumanlari(basliklar):
    if not basliklar:
        return []
    arg = []
    ua = basliklar.get("User-Agent")
    if ua:
        arg += ["-user_agent", ua]
    digerleri = "".join(f"{k}: {v}\r\n" for k, v in basliklar.items() if k.lower() != "user-agent")
    if digerleri:
        arg += ["-headers", digerleri]
    return arg


def akislari_incele(url, basliklar):
    """ffprobe ile akışları listeler (önbellekli)."""
    onbellekte = _probe_onbellek.al(url)
    if onbellekte is not None:
        return onbellekte
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise KaynakHatasi("ffprobe bulunamadi (FFmpeg kurulu mu?)")
    komut = [ffprobe, "-v", "error", "-of", "json", "-show_streams",
             "-analyzeduration", "5000000", "-probesize", "5000000",
             *_baslik_argumanlari(basliklar), url]
    try:
        cikti = subprocess.run(komut, capture_output=True, timeout=PROBE_ZAMAN_ASIMI,
                               creationflags=_GIZLI_PENCERE)
    except subprocess.TimeoutExpired:
        raise KaynakHatasi("Kaynak zamaninda yanit vermedi (ffprobe)")
    if cikti.returncode != 0:
        raise KaynakHatasi("Kaynak okunamadi: " + cikti.stderr.decode("utf-8", "ignore").strip()[-300:])
    akislar = json.loads(cikti.stdout or b"{}").get("streams", [])
    _probe_onbellek.koy(url, akislar)
    return akislar


def _video_sec(akislar):
    videolar = [a for a in akislar if a.get("codec_type") == "video"
                and a.get("disposition", {}).get("attached_pic") != 1]
    if not videolar:
        return None
    uygun = [a for a in videolar if (a.get("height") or 0) <= MAKS_YUKSEKLIK] or videolar
    # H.264'ü tercih et (kopyalanabilir), sonra en yüksek çözünürlük
    uygun.sort(key=lambda a: (a.get("codec_name") == "h264", a.get("height") or 0,
                              int(a.get("bit_rate") or 0)), reverse=True)
    return uygun[0]


def _ses_sec(akislar):
    sesler = [a for a in akislar if a.get("codec_type") == "audio"]
    if not sesler:
        return None
    sesler.sort(key=lambda a: (a.get("codec_name") == "aac", -(a.get("channels") or 2)), reverse=True)
    return sesler[0]


def _video_kopyalanabilir(v):
    return (v.get("codec_name") == "h264"
            and v.get("pix_fmt") in (None, "yuv420p", "yuvj420p")
            and (v.get("profile") or "").lower() in ("", "baseline", "constrained baseline", "main", "high"))


def _ses_kopyalanabilir(a):
    return a.get("codec_name") == "aac" and (a.get("channels") or 2) <= 2


# ---------------------------------------------------------------- ffmpeg komutu
def ffmpeg_komutu(girdiler):
    """girdiler: [(url, basliklar)]  ->  (komut listesi, özet metni)"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise KaynakHatasi("ffmpeg bulunamadi (FFmpeg kurulu mu?)")

    komut = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    secimler = []  # (girdi_no, akış bilgisi)
    for i, (url, basliklar) in enumerate(girdiler):
        akislar = akislari_incele(url, basliklar)
        secimler.append((i, akislar))
        komut += _baslik_argumanlari(basliklar)
        if url.lower().startswith("http"):
            komut += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        komut += ["-i", url]

    video = ses = None
    for i, akislar in secimler:
        if video is None and (v := _video_sec(akislar)):
            video = (i, v)
        if ses is None and (a := _ses_sec(akislar)):
            ses = (i, a)
    if video is None:
        raise KaynakHatasi("Kaynakta video akisi bulunamadi")

    vi, v = video
    komut += ["-map", f"{vi}:{v['index']}"]
    if _video_kopyalanabilir(v):
        komut += ["-c:v", "copy"]
        v_ozet = f"video {v.get('codec_name')} {v.get('height')}p kopya"
    else:
        komut += ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main",
                  "-pix_fmt", "yuv420p", "-crf", "22", "-maxrate", "6M", "-bufsize", "12M",
                  "-vf", f"scale=-2:'min({MAKS_YUKSEKLIK},ih)'", "-g", "50"]
        v_ozet = f"video {v.get('codec_name')} {v.get('height')}p -> h264 (donusum)"

    if ses:
        si, a = ses
        komut += ["-map", f"{si}:{a['index']}"]
        if _ses_kopyalanabilir(a):
            komut += ["-c:a", "copy"]
            a_ozet = "ses aac kopya"
        else:
            komut += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
            a_ozet = f"ses {a.get('codec_name')} {a.get('channels')}ch -> aac 2ch"
    else:
        a_ozet = "ses yok"

    komut += ["-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]
    return komut, f"{v_ozet}, {a_ozet}"


# ---------------------------------------------------------------- süreç yönetimi
_aktif = {}
_aktif_kilit = threading.Lock()


def akis_baslat(anahtar, girdiler):
    """ffmpeg'i başlatır. Aynı yayın için önceki süreç varsa kapatır
    (NSPlayer aynı isteği art arda birkaç kez gönderiyor)."""
    komut, ozet = ffmpeg_komutu(girdiler)
    with _aktif_kilit:
        eski = _aktif.pop(anahtar, None)
    if eski and eski.poll() is None:
        eski.kill()
    surec = subprocess.Popen(komut, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, bufsize=0, creationflags=_GIZLI_PENCERE)
    with _aktif_kilit:
        _aktif[anahtar] = surec

    def _stderr_topla():
        satirlar = surec.stderr.read().decode("utf-8", "ignore").strip().splitlines()
        if satirlar:
            _kayit("    !!! ffmpeg: " + " | ".join(satirlar[-5:])[:600] + "\n")
    threading.Thread(target=_stderr_topla, daemon=True).start()
    return surec, ozet


def akis_bitir(anahtar, surec):
    if surec.poll() is None:
        surec.kill()
    try:
        surec.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    with _aktif_kilit:
        if _aktif.get(anahtar) is surec:
            _aktif.pop(anahtar, None)


def girdileri_hazirla(f):
    """Bir link kaydı için ffmpeg girdilerini döndürür."""
    if f["mod"] == "sayfa":
        return sayfa_coz(f["url"])
    return [(f["url"], {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})]
