"""
Ayarlar ve güvenlik
-------------------
- ayarlar.json: kullanıcı adı, şifre, port, klasör ve diğer ayarlar (kaynak koddan ayrı)
- Yalnızca yerel ağdaki istemcilere hizmet
- Kullanıcı URL'lerinin doğrulanması ve SSRF'e karşı hedef adres kontrolü
  (yönlendirmelerin her adımı dahil)
- Loglarda şifre, token ve imzalı bağlantı parametrelerinin maskelenmesi
- Panel formları için CSRF koruması
"""

import hashlib
import http.client
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse, urlsplit

KLASOR = Path(__file__).resolve().parent
AYAR_DOSYASI = KLASOR / "ayarlar.json"

VARSAYILAN_AYARLAR = {
    "kullanici": "eyup",
    "sifre": "1234",
    "port": 80,
    "yedek_port": 8000,
    "film_klasoru": "",            # boş: bu klasörün bir üstündeki "Filmler"
    "maks_yukseklik": 1080,        # HLS/DASH/sayfa için en yüksek çözünürlük (720 / 1080)
    "playwright": False,          # isteğe bağlı dinamik sayfa çözümleyicisi
    "hls_vod_sarma": False,       # uyumlu HLS VOD için yerel oynatma listesi
    "yerel_ag_kaynaklari": False,  # linkler ev ağındaki adreslere (NAS vb.) gidebilsin mi
    "izinli_istemci_aglari": [     # sunucuya bağlanabilecek cihazlar
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "::1/128", "fe80::/10", "fc00::/7",
    ],
}


def _ayarlari_yukle():
    ayar = dict(VARSAYILAN_AYARLAR)
    if AYAR_DOSYASI.exists():
        try:
            ayar.update(json.loads(AYAR_DOSYASI.read_text(encoding="utf-8-sig")))
        except (ValueError, OSError) as e:
            raise SystemExit(f"ayarlar.json okunamadi: {e}")
    else:
        # İlk çalıştırma: mevcut değerlerle dosyayı oluştur (TV ayarı bozulmasın)
        AYAR_DOSYASI.write_text(json.dumps(ayar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ayar["_aglar"] = [ipaddress.ip_network(a, strict=False) for a in ayar["izinli_istemci_aglari"]]
    return ayar


AYAR = _ayarlari_yukle()

# https doğrulaması: varsa güncel 'certifi' listesi (Windows deposundaki süresi dolmuş kökler yüzünden)
try:
    import certifi
    SSL_BAGLAMI = ssl.create_default_context(cafile=certifi.where())
    SSL_KAYNAGI = "certifi"
except ImportError:
    SSL_BAGLAMI = ssl.create_default_context()
    SSL_KAYNAGI = "Windows deposu (certifi kurulu degil)"


# ---------------------------------------------------------------- istemci kısıtı
def istemci_izinli(ip):
    try:
        adres = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if adres.version == 6 and adres.ipv4_mapped:
        adres = adres.ipv4_mapped
    return any(adres in ag for ag in AYAR["_aglar"])


# ---------------------------------------------------------------- maskeleme
_HASSAS_PARAMETRE = re.compile(
    r"(?i)([?&;](?:password|passwd|pass|pwd|sifre|token|access_token|auth|authorization|key|apikey|api_key"
    r"|sig|signature|secret|jeton|session|sessionid|hdnts|hdnea|policy|key-pair-id|x-amz-[a-z-]+|x-goog-[a-z-]+"
    r"|expires|exp|st|e|hash|md5)=)[^&#\s\"']*")
_YOL_SIFRESI = re.compile(r"(/(?:movie|live)/[^/\s]+/)([^/\s]+)(/)")
_HLS_YOLU = re.compile(r"(/hls/)[A-Za-z0-9_-]{24}(?=/)")
_URL_KIMLIK = re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@")


def maskele(metin):
    """Loglara yazılmadan önce şifre ve token'ları gizler."""
    if not metin:
        return metin
    metin = _HASSAS_PARAMETRE.sub(r"\1***", metin)
    metin = _YOL_SIFRESI.sub(r"\1***\3", metin)
    metin = _HLS_YOLU.sub(r"\1***", metin)
    metin = _URL_KIMLIK.sub(r"\1***@", metin)
    sifre = AYAR.get("sifre")
    if sifre and len(sifre) >= 6:  # kısa şifreler sayılarla çakışmasın (parametre/yol maskesi yeterli)
        metin = metin.replace(sifre, "***")
    return metin


# ---------------------------------------------------------------- URL doğrulama ve SSRF
class GuvenlikHatasi(Exception):
    pass


def url_bicim_hatasi(adres):
    """Biçim kontrolü. Hata varsa açıklama, yoksa None."""
    if not adres:
        return "Adres boş."
    if len(adres) > 2000:
        return "Adres çok uzun."
    if any(ord(c) <= 32 or ord(c) == 127 or c in "|\\\\" for c in adres):
        return "Adres boşluk, kontrol karakteri, ters eğik çizgi veya | içeremez."
    try:
        u = urlsplit(adres)
        if u.scheme not in ("http", "https"):
            return "Adres http:// veya https:// ile başlamalı."
        if not u.hostname or "%" in u.hostname:
            return "Adreste geçerli sunucu adı yok."
        if u.username is not None or u.password is not None:
            return "Adres kullanıcı adı veya şifre içeremez."
        if u.port == 0:
            return "Adresteki port geçersiz."
        u.hostname.encode("idna")
    except (ValueError, UnicodeError):
        return "Sunucu adı veya port geçersiz."
    return None


def _adres_yasakli_mi(ip, yerel):
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified
            or ip.is_reserved or getattr(ip, "is_site_local", False)):
        return True
    # NAS izni sadece özel LAN aralıklarını kapsar.
    if yerel and any(ip in ag for ag in _YEREL_KAYNAK_AGLARI):
        return False
    return not ip.is_global or any(ip in ag for ag in _GECIS_AGLARI)


_YEREL_KAYNAK_AGLARI = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12",
                                                     "192.168.0.0/16", "fc00::/7")))
_GECIS_AGLARI = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48",
                                              "2001::/32", "2002::/16")))
_YONLENDIRMELER = {301, 302, 303, 307, 308}
_GECICI_HTTP = {408, 429, 500, 502, 503, 504}


def hedef_kontrol(adres, *, yerel=None):
    hata = url_bicim_hatasi(adres)
    if hata:
        raise GuvenlikHatasi(hata)
    u = urlsplit(adres)
    if yerel is None:
        yerel = AYAR["yerel_ag_kaynaklari"]
    port = u.port or (443 if u.scheme == "https" else 80)
    bilgiler = socket.getaddrinfo(u.hostname.encode("idna").decode(), port, proto=socket.IPPROTO_TCP)
    if not bilgiler or any(_adres_yasakli_mi(ipaddress.ip_address(b[4][0]), yerel) for b in bilgiler):
        raise GuvenlikHatasi(f"{u.hostname} adresine izin verilmiyor.")
    return bilgiler


def _tek_istek(adres, basliklar, zaman_asimi, metod, veri, yerel):
    u = urlsplit(adres)
    port = u.port or (443 if u.scheme == "https" else 80)
    hedefler = hedef_kontrol(adres, yerel=yerel)
    zaman_siniri = time.monotonic() + zaman_asimi

    def baglan(_adres, _timeout, _source_address):
        # Doğrulanan sockaddr'a bağlan. Host ve TLS SNI korunur.
        son_hata = None
        for aile, tip, protokol, _, sockaddr in hedefler:
            kalan = zaman_siniri - time.monotonic()
            if kalan <= 0:
                raise TimeoutError("Bağlantı zaman aşımına uğradı.")
            try:
                with socket.socket(aile, tip, protokol) as soket:
                    soket.settimeout(min(kalan, 3))
                    soket.connect(sockaddr)
                    baglanti = soket.dup()
                    baglanti.settimeout(max(0.1, zaman_siniri - time.monotonic()))
                    return baglanti
            except OSError as e:
                son_hata = e
        raise son_hata

    host = u.hostname.encode("idna").decode()
    if u.scheme == "https":
        bag = http.client.HTTPSConnection(host, port, timeout=zaman_asimi, context=SSL_BAGLAMI)
    else:
        bag = http.client.HTTPConnection(host, port, timeout=zaman_asimi)
    bag._create_connection = baglan
    yol = quote(u.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if u.query:
        yol += "?" + quote(u.query, safe="/?%:@!$&'()*+,;=-._~[]")
    try:
        bag.request(metod, yol, body=veri, headers={"Connection": "close", **basliklar})
        cevap = bag.getresponse()
    except BaseException:
        bag.close()
        raise
    # bag.close() burada yanıtı da kapatır: sunucu "Connection: close"u yansıtmayıp bağlantıyı
    # açık tutarsa (keep-alive) gövde okunamaz. Soketi bırak; yanıtın dosya nesnesi açık
    # olduğu sürece soket yaşar, yanıt kapanınca gerçekten kapanır (http.client'in will_close yolu).
    soket, bag.sock = bag.sock, None
    if soket is not None:
        soket.close()
    cevap.url = adres
    return cevap


def guvenli_ac(adres, basliklar=None, zaman_asimi=8, *, metod="GET", veri=None, yerel=None, deneme=2):
    """Yönlendirmelerin her adımını ve gerçek socket adresini doğrular."""
    basliklar = {k.title(): v for k, v in (basliklar or {}).items() if k.lower() in
                 {"accept", "accept-language", "content-type", "user-agent", "range", "if-range", "origin"}}
    bitis = time.monotonic() + zaman_asimi * deneme
    for _ in range(6):
        for i in range(deneme):
            kalan = bitis - time.monotonic()
            if kalan <= 0:
                raise TimeoutError("Kaynak bağlantısı zaman aşımına uğradı.")
            try:
                cevap = _tek_istek(adres, basliklar, min(kalan, zaman_asimi), metod, veri, yerel)
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, http.client.HTTPException):
                if metod not in ("GET", "HEAD") or i == deneme - 1:
                    raise
            else:
                if cevap.status not in _GECICI_HTTP or metod not in ("GET", "HEAD") or i == deneme - 1:
                    break
                cevap.close()
            time.sleep(0.25 * (i + 1))
        konum = cevap.headers.get("Location")
        if cevap.status in _YONLENDIRMELER and konum:
            with cevap:
                if cevap.status == 303 or (cevap.status in (301, 302) and metod == "POST"):
                    metod, veri = "GET", None
                hedef = urljoin(adres, konum)
                if urlsplit(adres)[:2] != urlsplit(hedef)[:2]:
                    if veri is not None:
                        raise GuvenlikHatasi("Gövde farklı bir sunucuya yönlendirilemez.")
                    basliklar.pop("Origin", None)
                adres = hedef
            continue
        if cevap.status >= 400:
            raise urllib.error.HTTPError(adres, cevap.status, cevap.reason, cevap.headers, cevap)
        return cevap
    raise GuvenlikHatasi("Kaynak çok fazla yönlendirme döndürüyor.")


# ---------------------------------------------------------------- CSRF
_GIZLI = secrets.token_bytes(32)


def csrf_jetonu():
    return hmac.new(_GIZLI, b"panel-form", hashlib.sha256).hexdigest()[:32]


def csrf_gecerli(jeton, origin, referer, host):
    if len(jeton or "") != 32 or not jeton.isascii() or not hmac.compare_digest(jeton, csrf_jetonu()):
        return False
    kaynak_adres = origin or referer
    if kaynak_adres:
        try:
            u = urlparse(kaynak_adres)
            return u.scheme in ("http", "https") and bool(host) and u.netloc.lower() == host.lower()
        except ValueError:
            return False
    return True  # Origin/Referer göndermeyen tarayıcılarda jeton yeterli
