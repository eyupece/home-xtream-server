"""
Kaynak katmanı
--------------
linkler.txt'deki bir bağlantıyı televizyonun oynatabileceği bir akışa çevirir.

Modlar:
  dogrudan : TV'nin doğrudan oynattığı MP4/TS (H.264 + AAC) -> server.py'deki Range'li proxy
  akis     : HLS / DASH ya da TV'ye uymayan dosya -> ffmpeg ile MPEG-TS (kopya veya dönüşüm)
  sayfa    : video içeren web sayfası -> HTML, yt-dlp veya Playwright medya adresini bulur, sonra MPEG-TS

Tür tespiti uzantıya bağlı değildir: kaynak_incele() Content-Type, dosya imzası ve ffprobe
ile türü, kodekleri ve TV'de oynayıp oynamayacağını belirler. Oynatma ve test aynı karar
fonksiyonunu (plan_cikar) kullanır.

Doğrulanmış TV uyumluluğu (Next, NSPlayer/9.0): MP4 + Range, MPEG-TS (dosya ve uzunluksuz akış),
H.264 Main/High (1080p'ye kadar), AAC stereo.

DRM'li ya da erişim korumalı kaynaklar aşılmaya çalışılmaz; anlaşılır bir hata döner.
"""

from collections import OrderedDict
from contextlib import contextmanager
from importlib.util import find_spec
import http.client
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
import medya_ag
import sayfa_cozucu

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
    return min(1080, max(2, int(guvenlik.AYAR.get("maks_yukseklik") or 1080)))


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
    return {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe"), "yt-dlp": ytdlp,
            "playwright": find_spec("playwright") is not None}


# ---------------------------------------------------------------- hata ve önbellek
class KaynakHatasi(Exception):
    pass


def anlasilir_hata(e):
    """Teknik hatayı panelde gösterilecek bir cümleye çevirir."""
    if isinstance(e, guvenlik.GuvenlikHatasi):
        return f"Güvenlik: {e}"
    if isinstance(e, urllib.error.HTTPError):
        e.close()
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
    return guvenlik.maskele(metin)[:300]


class _Onbellek:
    def __init__(self, sure, kapasite=128):
        self.sure, self.kapasite = sure, kapasite
        self.veri, self.kilit = OrderedDict(), threading.Lock()

    def _temizle(self, simdi):
        for k, (bitis, _) in list(self.veri.items()):
            if bitis <= simdi:
                del self.veri[k]

    def al(self, anahtar):
        with self.kilit:
            self._temizle(time.monotonic())
            if anahtar in self.veri:
                self.veri.move_to_end(anahtar)
                return self.veri[anahtar][1]
        return None

    def koy(self, anahtar, deger):
        with self.kilit:
            simdi = time.monotonic()
            self._temizle(simdi)
            self.veri[anahtar] = (simdi + self.sure, deger)
            self.veri.move_to_end(anahtar)
            while len(self.veri) > self.kapasite:
                self.veri.popitem(last=False)

    def sil(self, anahtar):
        with self.kilit:
            self.veri.pop(anahtar, None)


_hazir_onbellek = _Onbellek(COZUM_ONBELLEK_SN)
_ts_onbellek = _Onbellek(6 * 3600, 32)   # HLS medya listesi -> TS parça listesi (boyut ve süreleriyle)

# ---------------------------------------------------------------- başlangıç konumu
# TV'nin TS oynatıcısı (NSPlayer) bayt konumuyla sarmıyor. Panelden seçilen başlangıç, bir
# sonraki oynatmada uygulanır: birleşik HLS'te ilgili parçadan, FFmpeg akışında -ss ile.
# Bellekte tutulur; sunucu yeniden başlayınca sıfırlanır.
_baslangiclar = {}
_baslangic_kilit = threading.Lock()


def sure_coz(metin):
    """'15' (dakika), '15:30' (dk:sn) veya '1:05:00' (sa:dk:sn) -> saniye. Geçersizse ValueError."""
    metin = (metin or "").strip()
    if not metin:
        return 0
    parcalar = metin.split(":")
    if len(parcalar) > 3 or not all(p.strip().isdigit() for p in parcalar):
        raise ValueError("Başlangıç 15, 15:30 veya 1:05:00 biçiminde olmalı.")
    sayilar = [int(p) for p in parcalar]
    if len(sayilar) == 1:
        return sayilar[0] * 60
    if any(x >= 60 for x in sayilar[1:]):
        raise ValueError("Dakika ve saniye 60'tan küçük olmalı.")
    saniye = 0
    for x in sayilar:
        saniye = saniye * 60 + x
    return saniye


def baslangic_al(adres):
    with _baslangic_kilit:
        return _baslangiclar.get(adres, 0)


def baslangic_ayarla(adres, saniye):
    with _baslangic_kilit:
        if saniye > 0:
            _baslangiclar[adres] = saniye
        else:
            _baslangiclar.pop(adres, None)
_probe_onbellek = _Onbellek(PROBE_ONBELLEK_SN)
BASLIKLAR = {"User-Agent": VARSAYILAN_UA}
_BILINEN_MEDYA = {"mp4", "ts", "mkv", "avi", "flv", "hls", "dash"}
_MEDYA_DEMUX = "mov,mpegts,matroska,webm,avi,flv,mpeg,asf,hls,dash,aac,mp3,ogg,flac,wav"


def koklama(adres, basliklar=None, *, yerel=None):
    """İlk birkaç KB ve Content-Type ile uzantısız kaynakları ayırır."""
    basliklar = {**(basliklar or BASLIKLAR), "Range": "bytes=0-4095", "Accept": "*/*"}
    try:
        cevap = guvenlik.guvenli_ac(adres, basliklar, yerel=yerel)
    except urllib.error.HTTPError as e:
        if e.code != 416:
            raise
        e.close()
        basliklar.pop("Range")
        cevap = guvenlik.guvenli_ac(adres, basliklar, yerel=yerel)
    with cevap:
        return medya_ag.tur_belirle(cevap.read(4096), cevap.headers.get("Content-Type")), cevap.geturl()


# Alan adına özel, belgelenmiş ve anonim API'ler. Çağrılabilirler guvenli_ac
# kullanarak açık medya adreslerini bir liste halinde döndürür.
SAGLAYICI_COZUCULERI = {}


def _acik_medya(adresler):
    for aday in adresler[:8]:
        if guvenlik.url_bicim_hatasi(aday):
            continue
        try:
            tur, _ = koklama(aday, yerel=False)
        except urllib.error.HTTPError as e:
            e.close()
            continue
        except (guvenlik.GuvenlikHatasi, OSError, http.client.HTTPException):
            continue
        if tur in _BILINEN_MEDYA:
            return [(aday, BASLIKLAR)]
    return None


def sayfa_coz(adres):
    try:
        saglayici = SAGLAYICI_COZUCULERI.get(urlparse(adres).hostname)
        if saglayici and (girdiler := _acik_medya(saglayici(adres))):
            return girdiler, "Sağlayıcı API'si"
        if girdiler := _acik_medya(sayfa_cozucu.html_coz(adres, BASLIKLAR)):
            return girdiler, "HTML5 / video metadata"
        if sonuc := sayfa_cozucu.ytdlp_coz(adres, maks_yukseklik()):
            girdiler, aciklama = sonuc
            for url, _ in girdiler:
                guvenlik.hedef_kontrol(url, yerel=False)
            return girdiler, aciklama
        adaylar, blob = sayfa_cozucu.playwright_coz(adres, BASLIKLAR)
        if girdiler := _acik_medya(adaylar):
            return girdiler, "Playwright / Blob kaynağı" if blob else "Playwright / HTML5"
        if blob:
            raise KaynakHatasi("Tarayıcıdaki Blob için açık medya adresi bulunamadı. Ekran yansıtmayı kullanın.")
    except sayfa_cozucu.CozumEngeli as e:
        raise KaynakHatasi(str(e)) from e
    if not guvenlik.AYAR["playwright"]:
        raise KaynakHatasi("Açık medya adresi bulunamadı. Dinamik sayfalar için Playwright etkinleştirilebilir.")
    raise KaynakHatasi("Sayfada açık medya adresi bulunamadı.")


def _ag_argumanlari(tur=None):
    arg = ["-protocol_whitelist", medya_ag.PROTOKOLLER, "-format_whitelist", _MEDYA_DEMUX,
           "-rw_timeout", str(AG_ZAMAN_ASIMI_US)]
    if tur in ("hls", "dash"):
        arg += ["-f", tur]
    return arg


def akislari_incele(url, basliklar, tur=None, *, yenile=False):
    """ffprobe ile akışları ve kapsayıcıyı listeler (önbellekli)."""
    tur = tur if tur in ("hls", "dash") else None
    anahtar = (url, tuple(sorted(basliklar.items())), tur)
    onbellekte = _probe_onbellek.al(anahtar)
    if not yenile and onbellekte is not None:
        return onbellekte
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise KaynakHatasi("ffprobe bulunamadı (FFmpeg kurulu mu?)")
    with medya_ag.ffmpeg_ag([(url, basliklar)]) as (adresler, ortam):
        komut = [ffprobe, "-v", "error", "-of", "json",
                 "-show_entries", ("stream=index,codec_type,codec_name,pix_fmt,profile,width,height,"
                                   "bit_rate,channels:stream_disposition=attached_pic:format=format_name,duration"),
                 "-analyzeduration", "5000000", "-probesize", "5000000",
                 *_ag_argumanlari(tur), adresler[0]]
        kimlik = object()
        with _aktif_kilit:
            if _kapaniyor:
                raise KaynakHatasi("Sunucu kapanıyor.")
            surec = subprocess.Popen(komut, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, creationflags=_GIZLI_PENCERE, env=ortam)
            _aktif[kimlik] = surec
        try:
            cikti, _ = surec.communicate(timeout=PROBE_ZAMAN_ASIMI)
        except subprocess.TimeoutExpired as e:
            raise KaynakHatasi("Kaynak zamanında yanıt vermedi.") from e
        finally:
            akis_bitir(kimlik, surec)
    if surec.returncode != 0:
        raise KaynakHatasi("ffprobe kaynağı okuyamadı. Biçimi ve kaynağın açık erişimini kontrol edin.")
    veri = json.loads(cikti or b"{}")
    sonuc = {"akislar": veri.get("streams", []), "bicim": veri.get("format", {})}
    _probe_onbellek.koy(anahtar, sonuc)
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
                              int(a["bit_rate"]) if str(a.get("bit_rate")).isdigit() else 0), reverse=True)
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
            and 0 < (v.get("height") or 0) <= maks_yukseklik())


def _ses_kopyalanabilir(a):
    return a.get("codec_name") == "aac" and (a.get("channels") or 2) <= 2


# ---------------------------------------------------------------- karar: ne yapılacak?
def plan_cikar(girdiler, tur=None, *, yenile=False):
    """girdiler: [(url, basliklar)] -> seçilen akışlar ve yapılacak işlem.
    Oynatma (ffmpeg_komutu) ve panel testi (kaynak_incele) bunu ortak kullanır."""
    secimler = []
    for i, (url, basliklar) in enumerate(girdiler):
        bicim = tur if len(girdiler) == 1 else None
        secimler.append((i, akislari_incele(url, basliklar, bicim, yenile=yenile)))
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


# ---------------------------------------------------------------- ortak karar: test + oynatma
_TUR_ADI = {"mp4": "MP4 dosyası", "ts": "MPEG-TS dosyası", "mkv": "Matroska/WebM dosyası",
            "avi": "AVI dosyası", "flv": "FLV dosyası", "hls": "HLS akışı", "dash": "DASH akışı",
            "bilinmiyor": "FFprobe ile tanınan medya"}
BEKLENEN_HATALAR = (KaynakHatasi, guvenlik.GuvenlikHatasi, urllib.error.URLError,
                   OSError, http.client.HTTPException, ValueError)


def _hazir_anahtar(adres, zorla):
    return adres, zorla, maks_yukseklik(), guvenlik.AYAR["hls_vod_sarma"], guvenlik.AYAR["playwright"]


def hazir_kaynak(adres, zorla="", *, yenile=False):
    anahtar = _hazir_anahtar(adres, zorla)
    if not yenile and (hazir := _hazir_onbellek.al(anahtar)):
        return hazir
    if yenile:
        _hazir_onbellek.sil(anahtar)
    tur, son = koklama(adres)
    sayfa = tur == "html" or zorla == "sayfa"
    plan = None
    if not sayfa and tur == "bilinmiyor":
        try:
            plan = plan_cikar([(son, BASLIKLAR)], yenile=yenile)
        except KaynakHatasi:
            sayfa = True
    if sayfa:
        girdiler, aciklama = sayfa_coz(son)
        tur_adi = f"Web sayfası ({aciklama})"
        tur = koklama(*girdiler[0], yerel=False)[0] if len(girdiler) == 1 else "bilinmiyor"
    else:
        girdiler = [(son, BASLIKLAR)]
        tur_adi = _TUR_ADI[tur]

    hls, zaman_turu = None, None
    if tur == "hls":
        hls = medya_ag.hls_sonlu(*girdiler[0], maks_yukseklik())
        zaman_turu = "vod" if hls else "canli"
        tur_adi += " · sonlu (VOD)" if hls else " · canlı veya açık uçlu"
    if plan is None:
        plan = plan_cikar(girdiler, tur, yenile=yenile)
    ses = plan["ses"][1] if plan["ses"] else None
    # NSPlayer'da denenmiş çok kanallı AAC doğrudan dosya yolunda korunur.
    dogrudan = (not sayfa and tur in TV_KAPSAYICILARI and zorla != "akis"
                and plan["video_kopya"] and (ses is None or ses.get("codec_name") == "aac"))
    vod_adresi = ts_birlesik = None
    if hls and not zorla and hls[1]:
        hedef = hls[0]
        vod_plan = plan if hedef == girdiler[0][0] else plan_cikar([(hedef, girdiler[0][1])], "hls", yenile=yenile)
        if vod_plan["video_kopya"] and vod_plan["ses_kopya"]:
            # TV .m3u8 kullanmıyorsa (Next/NSPlayer) aynı liste tek TS dosyası olarak sunulur
            ts_birlesik = hedef
            if guvenlik.AYAR["hls_vod_sarma"]:
                vod_adresi = hedef
    if not dogrudan and not shutil.which("ffmpeg"):
        raise KaynakHatasi("ffmpeg bulunamadı (FFmpeg kurulu mu?)")
    sonuc = {"plan": plan, "girdiler": girdiler, "tur": tur_adi, "tur_kodu": tur,
             "zaman_turu": zaman_turu, "vod_adresi": vod_adresi, "ts_birlesik": ts_birlesik,
             "dogrudan": dogrudan,
             "mod": "sayfa" if sayfa else "dogrudan" if dogrudan else "akis"}
    _hazir_onbellek.koy(anahtar, sonuc)
    return sonuc


def ts_parcalari_al(hazir, *, yenile=False):
    """Hazır kaynağın TS parça listesi (önbellekli). Uygun değilse None."""
    hedef = hazir.get("ts_birlesik")
    if not hedef:
        return None
    if not yenile and (onbellekte := _ts_onbellek.al(hedef)) is not None:
        return onbellekte or None
    parcalar = medya_ag.ts_parcalari(hedef, hazir["girdiler"][0][1])
    _ts_onbellek.koy(hedef, parcalar or [])
    return parcalar


def hazir_onbellekten(adres, zorla=""):
    return _hazir_onbellek.al(_hazir_anahtar(adres, zorla))


def kaynak_incele(adres, zorla="", *, yenile=False):
    baslangic = time.monotonic()
    rapor = {"adres": adres, "zorla": zorla}
    try:
        hazir = hazir_kaynak(adres, zorla, yenile=yenile)
        plan = hazir["plan"]
        v, a = plan["video"][1], plan["ses"][1] if plan["ses"] else None
        dogrudan = hazir["dogrudan"]
        ts_parca = None
        if not dogrudan and hazir.get("ts_birlesik"):
            try:
                ts_parca = ts_parcalari_al(hazir, yenile=yenile)
            except BEKLENEN_HATALAR:
                ts_parca = None
        if dogrudan:
            islem = "Doğrudan dosya aktarımı. Kaynak ve TV desteklerse ileri/geri sarma kullanılabilir."
        else:
            video = "video kopyalanır" if plan["video_kopya"] else "video H.264'e dönüştürülür"
            ses = "ses yok" if a is None else "ses kopyalanır" if plan["ses_kopya"] else "ses AAC stereo'ya dönüştürülür"
            islem = f"FFmpeg ile MPEG-TS. {video.capitalize()}, {ses}. MPEG-TS akışında sarma yok."
        if ts_parca:
            boyut = sum(p[2] for p in ts_parca) / 1024 / 1024
            islem = (f"{len(ts_parca)} HLS parçası tek MPEG-TS dosyası olarak birleştirilir ({boyut:.0f} MB, "
                     "dönüşüm yok). Filmler bölümünde ileri/geri sarma kullanılabilir.")
        notlar = ["Sonuç sunucu analizine dayanır. TV'deki oynatma ve sarma cihaz desteğine bağlıdır."]
        if hazir["vod_adresi"]:
            notlar.append("Filmler bölümünde istemci HLS VOD desteklerse segmentlerle ileri/geri sarma kullanılabilir.")
        if zorla == "dogrudan" and not dogrudan:
            notlar.append("Doğrudan dosya seçildi. Kaynak FFmpeg akışı gerektiriyor.")
        if dogrudan and a and (a.get("channels") or 2) > 2:
            notlar.append(f"Ses {a['channels']} kanal. TV sesi vermezse Akış türünü seçip stereoya dönüştürebilirsiniz.")
        if (v.get("height") or 0) > maks_yukseklik():
            notlar.append(f"Video {maks_yukseklik()}p sınırına göre küçültülür.")
        rapor.update({"durum": "tamam", "onerilen_mod": hazir["mod"], "vod": bool(hazir["vod_adresi"] or ts_parca),
                      "ts_birlesik": bool(ts_parca),
                      "tur": hazir["tur"], "tur_kodu": hazir["tur_kodu"],
                      "video": _video_metni(v), "ses": _ses_metni(a), "sure_sn": plan["sure_sn"],
                      "cozunurluk": f"{v.get('width')}x{v.get('height')}", "islem": islem, "notlar": notlar,
                      "donusum": not dogrudan and not (plan["video_kopya"] and plan["ses_kopya"])})
    except BEKLENEN_HATALAR as e:
        rapor.update({"durum": "hata", "hata": anlasilir_hata(e)})
    rapor["sure"] = round(time.monotonic() - baslangic, 1)
    return rapor


# ---------------------------------------------------------------- ffmpeg komutu
def ffmpeg_komutu(adresler, plan, tur=None, baslangic=0):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise KaynakHatasi("ffmpeg bulunamadı (FFmpeg kurulu mu?)")
    komut = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    atla = ["-ss", f"{baslangic:.3f}"] if baslangic > 0 else []  # girdi tarafında atla: hızlı, kopyada da çalışır
    for url in adresler:
        komut += [*_ag_argumanlari(tur if len(adresler) == 1 else None), "-reconnect", "1", "-reconnect_delay_max", "2",
                  *atla, "-i", url]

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
_kapaniyor = False
_STDERR_SINIRI = 8192


def _oldur(surec):
    if surec.poll() is None:
        try:
            surec.kill()
        except ProcessLookupError:
            pass


def _stderr_topla(surec):
    son = bytearray()
    with surec.stderr:
        while veri := surec.stderr.read(4096):
            son.extend(veri)
            del son[:-_STDERR_SINIRI]
    if son:
        hata = guvenlik.maskele(son.decode("utf-8", "replace").strip())
        _kayit("    !!! ffmpeg: " + " | ".join(hata.splitlines()[-5:])[-600:] + "\n")


def akis_baslat(anahtar, komut, ortam):
    """Aynı istemci ve yayın için öldürme, başlatma ve kayıt tek adımda gerçekleşir."""
    with _aktif_kilit:
        if _kapaniyor:
            raise KaynakHatasi("Sunucu kapanıyor.")
        if eski := _aktif.get(anahtar):
            _oldur(eski)
            eski.wait(timeout=5)
        surec = subprocess.Popen(komut, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 stdin=subprocess.DEVNULL, bufsize=0, creationflags=_GIZLI_PENCERE,
                                 env=ortam)
        _aktif[anahtar] = surec
    threading.Thread(target=_stderr_topla, args=(surec,), daemon=True).start()
    return surec


@contextmanager
def akis_oturumu(anahtar, hazir, baslangic=0):
    with medya_ag.ffmpeg_ag(hazir["girdiler"]) as (adresler, ortam):
        komut, ozet = ffmpeg_komutu(adresler, hazir["plan"], hazir["tur_kodu"], baslangic)
        surec = akis_baslat(anahtar, komut, ortam)
        try:
            yield surec, ozet
        finally:
            akis_bitir(anahtar, surec)


def ilk_veriyi_bekle(surec):
    zamanlayici = threading.Timer(ILK_VERI_ZAMAN_ASIMI, _oldur, args=(surec,))
    zamanlayici.daemon = True
    zamanlayici.start()
    try:
        return surec.stdout.read(PARCA)
    finally:
        zamanlayici.cancel()


def akis_bitir(anahtar, surec):
    _oldur(surec)
    try:
        surec.wait(timeout=5)
    finally:
        surec.stdout.close()
        with _aktif_kilit:
            if _aktif.get(anahtar) is surec:
                _aktif.pop(anahtar, None)


def hepsini_kapat():
    global _kapaniyor
    with _aktif_kilit:
        _kapaniyor = True
        surecler = list(_aktif.values())
        _aktif.clear()
    for s in surecler:
        _oldur(s)
    for s in surecler:
        try:
            s.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    medya_ag.kapat()


def aktif_surec_sayisi():
    with _aktif_kilit:
        return sum(1 for s in _aktif.values() if s.poll() is None)
