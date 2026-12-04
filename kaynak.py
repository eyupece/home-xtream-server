"""
Kaynak katmanı
--------------
linkler.txt'deki bir bağlantıyı televizyonun oynatabileceği bir akışa çevirir.

Modlar:
  dogrudan : TV'nin doğrudan oynattığı MP4/TS (H.264 + AAC) -> server.py'deki Range'li proxy
  akis     : HLS / DASH ya da TV'ye uymayan dosya -> ffmpeg ile MPEG-TS (kopya veya dönüşüm)
  sayfa    : video içeren web sayfası -> yt-dlp gerçek adresi bulur, sonra 'akis' gibi

Tür tespiti uzantıya bağlı değildir: kaynak_incele() Content-Type, dosya imzası ve ffprobe
ile türü, kodekleri ve TV'de oynayıp oynamayacağını belirler. Oynatma ve test aynı karar
fonksiyonunu (plan_cikar) kullanır.

Doğrulanmış TV uyumluluğu (Next, NSPlayer/9.0): MP4 + Range, MPEG-TS (dosya ve uzunluksuz akış),
H.264 Main/High (1080p'ye kadar), AAC stereo.

DRM'li ya da erişim korumalı kaynaklar aşılmaya çalışılmaz; anlaşılır bir hata döner.
"""

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
from pathlib import Path
from urllib.parse import urlparse

import guvenlik

DOGRUDAN_UZANTILAR = {".mp4", ".m4v", ".mov", ".ts", ".mkv", ".avi", ".webm", ".mpg", ".mpeg"}
AKIS_UZANTILAR = {".m3u8", ".mpd"}
MODLAR = {"dogrudan", "akis", "sayfa"}
TV_KAPSAYICILARI = {"mp4", "ts"}   # TV'de doğrudan (sarmalı) oynayan kapsayıcılar

COZUM_ONBELLEK_SN = 120        # yt-dlp sonuçları (imzalı adresler kısa ömürlü olabilir)
PROBE_ONBELLEK_SN = 600
PROBE_ZAMAN_ASIMI = 30
ILK_VERI_ZAMAN_ASIMI = 45      # ffmpeg bu sürede veri üretmezse kapatılır
AG_ZAMAN_ASIMI_US = 15_000_000 # ffmpeg ağ okuma zaman aşımı (mikrosaniye)
PARCA = 188 * 512              # TS paket boyutunun katı
VARSAYILAN_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

_WIN = os.name == "nt"
_GIZLI_PENCERE = subprocess.CREATE_NO_WINDOW if _WIN else 0

_kayit = print  # server.py kendi kayıt fonksiyonunu bağlar


def kayit_baglan(fonksiyon):
    global _kayit
    _kayit = fonksiyon


def maks_yukseklik():
    return int(guvenlik.AYAR.get("maks_yukseklik") or 1080)


# ---------------------------------------------------------------- hızlı sınıflandırma
def mod_belirle(adres, zorla=""):
    """Liste için hızlı (ağsız) tahmin. Kesin tür için kaynak_incele() kullanılır;
    panel, tespit sonucunu linkler.txt'ye 3. alan olarak yazar."""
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
    try:
        import yt_dlp
        ytdlp = yt_dlp.version.__version__
    except Exception:
        ytdlp = None
    return {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe"), "yt-dlp": ytdlp}


# ---------------------------------------------------------------- hata ve önbellek
class KaynakHatasi(Exception):
    pass


def anlasilir_hata(e):
    """Teknik hatayı panelde gösterilecek bir cümleye çevirir."""
    if isinstance(e, guvenlik.GuvenlikHatasi):
        return f"Güvenlik: {e}"
    if isinstance(e, urllib.error.HTTPError):
        return {401: "Kaynak giriş istiyor (401).",
                403: "Kaynak erişime izin vermiyor (403).",
                404: "Video bulunamadı, bağlantı ölü olabilir (404).",
                410: "Video kaldırılmış (410).",
                429: "Kaynak çok fazla istek nedeniyle geçici olarak reddediyor (429)."}.get(
            e.code, f"Kaynak hata döndü ({e.code}).")
    metin = str(e)
    if "CERTIFICATE_VERIFY_FAILED" in metin:
        return "https sertifikası doğrulanamadı (certifi kurulu mu?)."
    if "timed out" in metin or "10060" in metin or "TimeoutError" in repr(e):
        return "Kaynak zamanında yanıt vermedi."
    if "Name or service not known" in metin or "getaddrinfo" in metin or "11001" in metin:
        return "Sunucu adı bulunamadı."
    return metin[:300]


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


# ---------------------------------------------------------------- içerik koklama
def koklama(adres):
    """İlk birkaç KB'a ve Content-Type'a bakarak kaynağın gerçek türünü bulur.
    Dönüş: (tür, son_adres)  tür: mp4 | ts | mkv | avi | flv | hls | dash | html | bilinmiyor"""
    basliklar = {"User-Agent": VARSAYILAN_UA, "Range": "bytes=0-4095", "Accept": "*/*"}
    with guvenlik.guvenli_ac(adres, basliklar, zaman_asimi=15) as cevap:
        ct = (cevap.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        bas = cevap.read(4096)
        son_adres = cevap.geturl()
    metin = bas[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()

    if metin.startswith(b"#extm3u") or ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl",
                                               "audio/mpegurl", "audio/x-mpegurl"):
        return "hls", son_adres
    if b"<mpd" in metin or ct == "application/dash+xml":
        return "dash", son_adres
    if len(bas) >= 12 and bas[4:8] == b"ftyp":
        return "mp4", son_adres
    if len(bas) > 376 and bas[0] == 0x47 and bas[188] == 0x47 and bas[376] == 0x47:
        return "ts", son_adres
    if bas[:4] == b"\x1a\x45\xdf\xa3":
        return "mkv", son_adres
    if bas[:4] == b"RIFF" and bas[8:12] == b"AVI ":
        return "avi", son_adres
    if bas[:3] == b"FLV":
        return "flv", son_adres
    if metin.startswith((b"<!doctype html", b"<html")) or b"<html" in metin or ct in ("text/html", "application/xhtml+xml"):
        return "html", son_adres
    if ct in ("video/mp4", "video/quicktime"):
        return "mp4", son_adres
    if ct == "video/mp2t":
        return "ts", son_adres
    return "bilinmiyor", son_adres


# ---------------------------------------------------------------- sayfa çözümleme (yt-dlp)
def sayfa_coz(adres):
    """Web sayfasından oynatılabilir adres(ler)i ve gerekli HTTP başlıklarını bulur.
    Dönüş: ([(url, basliklar), ...], açıklama)"""
    onbellekte = _cozum_onbellek.al(adres)
    if onbellekte:
        return onbellekte
    guvenlik.hedef_kontrol(adres)
    try:
        import yt_dlp
    except ImportError:
        raise KaynakHatasi("yt-dlp kurulu değil: py -m pip install -U \"yt-dlp[default]\"")

    h = maks_yukseklik()
    secenekler = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        "socket_timeout": 20,
        # Önce TV'nin doğrudan oynattığı H.264'ü, sonra herhangi bir şeyi seç
        "format": (f"b[vcodec^=avc1][height<={h}]/bv*[vcodec^=avc1][height<={h}]+ba"
                   f"/b[height<={h}]/bv*[height<={h}]+ba/b"),
    }
    try:
        with yt_dlp.YoutubeDL(secenekler) as ydl:
            bilgi = ydl.extract_info(adres, download=False)
    except Exception as e:
        mesaj = str(e)
        if "Unsupported URL" in mesaj:
            raise KaynakHatasi("Bu sayfada desteklenen bir video bulunamadı.")
        if "DRM" in mesaj:
            raise KaynakHatasi("Video DRM korumalı; aktarılamaz.")
        if "Sign in" in mesaj or "login" in mesaj.lower():
            raise KaynakHatasi("Video giriş yapmayı gerektiriyor.")
        raise KaynakHatasi("Sayfa çözülemedi: " + guvenlik.maskele(mesaj)[:250])
    if bilgi.get("_type") == "playlist":
        girdiler = [g for g in (bilgi.get("entries") or []) if g]
        if not girdiler:
            raise KaynakHatasi("Sayfada oynatılabilir video bulunamadı.")
        bilgi = girdiler[0]
    if bilgi.get("_has_drm") or any(f.get("has_drm") for f in bilgi.get("requested_formats") or []):
        raise KaynakHatasi("Video DRM korumalı; aktarılamaz.")

    parcalar = bilgi.get("requested_formats") or [bilgi]
    sonuc = []
    for p in parcalar:
        if not p.get("url"):
            raise KaynakHatasi("yt-dlp adres döndürmedi.")
        guvenlik.hedef_kontrol(p["url"])
        sonuc.append((p["url"], dict(p.get("http_headers") or bilgi.get("http_headers") or {})))
    aciklama = f"{bilgi.get('extractor_key') or 'Genel'}: {(bilgi.get('title') or '')[:60]}"
    _kayit(f"    ... yt-dlp: {aciklama} / format {bilgi.get('format_id')}\n")
    _cozum_onbellek.koy(adres, (sonuc, aciklama))
    return sonuc, aciklama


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


def _ag_argumanlari(url):
    arg = ["-protocol_whitelist", guvenlik.FFMPEG_PROTOKOLLERI]
    if url.lower().startswith("http"):
        arg += ["-rw_timeout", str(AG_ZAMAN_ASIMI_US)]
    return arg


def akislari_incele(url, basliklar):
    """ffprobe ile akışları ve kapsayıcıyı listeler (önbellekli)."""
    onbellekte = _probe_onbellek.al(url)
    if onbellekte is not None:
        return onbellekte
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise KaynakHatasi("ffprobe bulunamadı (FFmpeg kurulu mu?)")
    komut = [ffprobe, "-v", "error", "-of", "json", "-show_streams", "-show_format",
             "-analyzeduration", "5000000", "-probesize", "5000000",
             *_ag_argumanlari(url), *_baslik_argumanlari(basliklar), url]
    try:
        cikti = subprocess.run(komut, capture_output=True, timeout=PROBE_ZAMAN_ASIMI,
                               creationflags=_GIZLI_PENCERE)
    except subprocess.TimeoutExpired:
        raise KaynakHatasi("Kaynak zamanında yanıt vermedi.")
    if cikti.returncode != 0:
        hata = cikti.stderr.decode("utf-8", "ignore").strip()
        for kod, aciklama in (("403", "Kaynak erişime izin vermiyor (403)."),
                              ("404", "Video bulunamadı, bağlantı ölü olabilir (404)."),
                              ("Invalid data", "Kaynak bir video değil ya da bozuk.")):
            if kod in hata:
                raise KaynakHatasi(aciklama)
        raise KaynakHatasi("Kaynak okunamadı: " + guvenlik.maskele(hata)[-250:])
    veri = json.loads(cikti.stdout or b"{}")
    sonuc = {"akislar": veri.get("streams", []), "bicim": veri.get("format", {})}
    _probe_onbellek.koy(url, sonuc)
    return sonuc


def _video_sec(akislar):
    videolar = [a for a in akislar if a.get("codec_type") == "video"
                and a.get("disposition", {}).get("attached_pic") != 1]
    if not videolar:
        return None
    h = maks_yukseklik()
    uygun = [a for a in videolar if (a.get("height") or 0) <= h] or videolar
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
            and (v.get("profile") or "").lower() in ("", "baseline", "constrained baseline", "main", "high")
            and (v.get("height") or 0) <= max(maks_yukseklik(), 1080))


def _ses_kopyalanabilir(a):
    return a.get("codec_name") == "aac" and (a.get("channels") or 2) <= 2


# ---------------------------------------------------------------- karar: ne yapılacak?
def plan_cikar(girdiler):
    """girdiler: [(url, basliklar)] -> seçilen akışlar ve yapılacak işlem.
    Oynatma (ffmpeg_komutu) ve panel testi (kaynak_incele) bunu ortak kullanır."""
    secimler = []
    for i, (url, basliklar) in enumerate(girdiler):
        secimler.append((i, akislari_incele(url, basliklar)))
    video = ses = None
    for i, bilgi in secimler:
        if video is None and (v := _video_sec(bilgi["akislar"])):
            video = (i, v)
        if ses is None and (a := _ses_sec(bilgi["akislar"])):
            ses = (i, a)
    if video is None:
        raise KaynakHatasi("Kaynakta video akışı bulunamadı.")
    sure = secimler[0][1]["bicim"].get("duration")
    return {
        "video": video, "ses": ses,
        "video_kopya": _video_kopyalanabilir(video[1]),
        "ses_kopya": ses is None or _ses_kopyalanabilir(ses[1]),
        "kapsayici": secimler[0][1]["bicim"].get("format_name", ""),
        "sure_sn": float(sure) if sure not in (None, "N/A") else None,
    }


def _video_metni(v):
    if not v:
        return "yok"
    return f"{v.get('codec_name')} {v.get('profile') or ''} {v.get('width')}x{v.get('height')}".replace("  ", " ")


def _ses_metni(a):
    if not a:
        return "yok"
    return f"{a.get('codec_name')} {a.get('channels')} kanal"


# ---------------------------------------------------------------- panel testi
def kaynak_incele(adres, zorla=""):
    """Bağlantıyı inceler ve panelde gösterilecek raporu döndürür. Ağ kullanır, yavaş olabilir."""
    baslangic = time.time()
    zorla = (zorla or "").strip().lower()
    rapor = {"adres": adres, "zorla": zorla}
    try:
        if zorla == "sayfa":
            tur, son = "html", adres
        else:
            tur, son = koklama(adres)
        rapor["tur_kodu"] = tur

        if tur == "html":
            girdiler, aciklama = sayfa_coz(adres)
            rapor["tur"] = f"Web sayfası ({aciklama})"
            onerilen = "sayfa"
        elif tur in ("hls", "dash"):
            girdiler = [(son, {"User-Agent": VARSAYILAN_UA})]
            rapor["tur"] = "HLS akışı" if tur == "hls" else "DASH akışı"
            onerilen = "akis"
        elif tur == "bilinmiyor":
            # Son çare: ffprobe tanıyorsa medya, tanımıyorsa sayfa olarak dene
            try:
                akislari_incele(son, {"User-Agent": VARSAYILAN_UA})
                girdiler = [(son, {"User-Agent": VARSAYILAN_UA})]
                rapor["tur"] = "Tanınmayan medya (ffprobe ile okunabildi)"
                onerilen = "akis"
            except KaynakHatasi:
                girdiler, aciklama = sayfa_coz(adres)
                rapor["tur"] = f"Web sayfası ({aciklama})"
                onerilen = "sayfa"
        else:
            girdiler = [(son, {"User-Agent": VARSAYILAN_UA})]
            rapor["tur"] = {"mp4": "MP4 dosyası", "ts": "MPEG-TS dosyası", "mkv": "Matroska/WebM dosyası",
                            "avi": "AVI dosyası", "flv": "FLV dosyası"}[tur]
            onerilen = None  # kodeklere göre aşağıda

        plan = plan_cikar(girdiler)
        v, a = plan["video"][1], plan["ses"][1] if plan["ses"] else None
        # Doğrudan oynatmada AAC yeterli: 5.1 AAC'li MP4 TV'de doğrudan oynadı (sarma çalıştı);
        # kanal sayısı yüzünden sarmayı kaybetmemek için yalnızca uyarı verilir.
        ses_dogrudan = a is None or a.get("codec_name") == "aac"
        if onerilen is None:
            onerilen = "dogrudan" if (tur in TV_KAPSAYICILARI and plan["video_kopya"] and ses_dogrudan) else "akis"

        rapor.update({
            "durum": "tamam", "onerilen_mod": onerilen,
            "video": _video_metni(v), "ses": _ses_metni(a),
            "cozunurluk": f"{v.get('width')}x{v.get('height')}" if v.get("height") else "",
            "sure_sn": plan["sure_sn"],
        })
        if onerilen == "dogrudan":
            rapor["islem"] = "Doğrudan oynar, dönüşüm yok, ileri/geri sarma var."
        else:
            parcalar = ["video kopyalanır" if plan["video_kopya"] else "video H.264'e dönüştürülür (CPU kullanır)",
                        "ses kopyalanır" if plan["ses_kopya"] else "ses AAC stereo'ya dönüştürülür"]
            rapor["islem"] = "ffmpeg: " + ", ".join(parcalar) + ". İleri/geri sarma yok."
        rapor["donusum"] = False if onerilen == "dogrudan" else not (plan["video_kopya"] and plan["ses_kopya"])
        rapor["oynatilabilir"] = True
        notlar = []
        if zorla and zorla != onerilen:
            notlar.append(f"Tür elle '{zorla}' seçilmiş; tespit edilen '{onerilen}'.")
        if onerilen == "dogrudan" and a and (a.get("channels") or 2) > 2:
            notlar.append(f"Ses {a.get('channels')} kanal: TV sesi vermezse türü 'Akış' seçin (stereoya çevrilir, sarma gider).")
        if (v.get("height") or 0) > maks_yukseklik():
            notlar.append(f"{maks_yukseklik()}p üstü; dönüşümde küçültülür.")
        rapor["notlar"] = notlar
    except (KaynakHatasi, guvenlik.GuvenlikHatasi, urllib.error.URLError, OSError, ValueError) as e:
        rapor.update({"durum": "hata", "oynatilabilir": False,
                      "hata": e.args[0] if isinstance(e, KaynakHatasi) else anlasilir_hata(e)})
    rapor["sure"] = round(time.time() - baslangic, 1)
    return rapor


# ---------------------------------------------------------------- ffmpeg komutu
def ffmpeg_komutu(girdiler):
    """girdiler: [(url, basliklar)]  ->  (komut listesi, özet metni)"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise KaynakHatasi("ffmpeg bulunamadı (FFmpeg kurulu mu?)")
    plan = plan_cikar(girdiler)

    komut = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    for url, basliklar in girdiler:
        komut += _ag_argumanlari(url) + _baslik_argumanlari(basliklar)
        if url.lower().startswith("http"):
            komut += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        komut += ["-i", url]

    vi, v = plan["video"]
    komut += ["-map", f"{vi}:{v['index']}"]
    if plan["video_kopya"]:
        komut += ["-c:v", "copy"]
        v_ozet = f"video {v.get('codec_name')} {v.get('height')}p kopya"
    else:
        h = maks_yukseklik()
        komut += ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main",
                  "-pix_fmt", "yuv420p", "-crf", "22", "-maxrate", "6M", "-bufsize", "12M",
                  "-vf", f"scale=-2:'min({h},ih)'", "-g", "50"]
        v_ozet = f"video {v.get('codec_name')} {v.get('height')}p -> h264 (donusum)"

    if plan["ses"]:
        si, a = plan["ses"]
        komut += ["-map", f"{si}:{a['index']}"]
        if plan["ses_kopya"]:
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
            _kayit("    !!! ffmpeg: " + guvenlik.maskele(" | ".join(satirlar[-5:]))[:600] + "\n")
    threading.Thread(target=_stderr_topla, daemon=True).start()
    return surec, ozet


def ilk_veriyi_bekle(surec):
    """İlk veriyi okur; ILK_VERI_ZAMAN_ASIMI içinde gelmezse süreci kapatır (b'' döner)."""
    zamanlayici = threading.Timer(ILK_VERI_ZAMAN_ASIMI, lambda: surec.poll() is None and surec.kill())
    zamanlayici.daemon = True
    zamanlayici.start()
    try:
        return surec.stdout.read(PARCA)
    finally:
        zamanlayici.cancel()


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


def hepsini_kapat():
    """Sunucu kapanırken açık ffmpeg süreçlerini bırakmaz."""
    with _aktif_kilit:
        surecler = list(_aktif.values())
        _aktif.clear()
    for s in surecler:
        if s.poll() is None:
            s.kill()


def aktif_surec_sayisi():
    with _aktif_kilit:
        return sum(1 for s in _aktif.values() if s.poll() is None)


def girdileri_hazirla(f):
    """Bir link kaydı için ffmpeg girdilerini döndürür."""
    if f["mod"] == "sayfa":
        return sayfa_coz(f["url"])[0]
    guvenlik.hedef_kontrol(f["url"])
    return [(f["url"], {"User-Agent": VARSAYILAN_UA})]
