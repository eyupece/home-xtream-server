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
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

KLASOR = Path(__file__).resolve().parent
AYAR_DOSYASI = KLASOR / "ayarlar.json"

VARSAYILAN_AYARLAR = {
    "kullanici": "eyup",
    "sifre": "1234",
    "port": 80,
    "yedek_port": 8000,
    "film_klasoru": "",            # boş: bu klasörün bir üstündeki "Filmler"
    "maks_yukseklik": 1080,        # HLS/DASH/sayfa için en yüksek çözünürlük (720 / 1080)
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
    r"|sig|signature|secret|session|sessionid|hdnts|hdnea|policy|key-pair-id|x-amz-[a-z-]+|x-goog-[a-z-]+"
    r"|expires|exp|st|e|hash|md5)=)[^&#\s\"']*")
_YOL_SIFRESI = re.compile(r"(/(?:movie|live)/[^/\s]+/)([^/\s]+)(/)")
_URL_KIMLIK = re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@")


def maskele(metin):
    """Loglara yazılmadan önce şifre ve token'ları gizler."""
    if not metin:
        return metin
    metin = _HASSAS_PARAMETRE.sub(r"\1***", metin)
    metin = _YOL_SIFRESI.sub(r"\1***\3", metin)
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
    if any(c in adres for c in "| \t\r\n"):
        return "Adres boşluk veya | karakteri içeremez."
    u = urlparse(adres)
    if u.scheme not in ("http", "https"):
        return "Adres http:// veya https:// ile başlamalı."
    if not u.hostname:
        return "Adreste sunucu adı yok."
    try:
        u.port
    except ValueError:
        return "Adresteki port geçersiz."
    return None


def _adres_yasakli_mi(ip):
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return "bu bilgisayarın veya ağın özel adresi"
    if ip.is_private and not AYAR["yerel_ag_kaynaklari"]:
        return "ev ağındaki bir cihaz (ayarlar.json: yerel_ag_kaynaklari)"
    return None


def hedef_kontrol(adres):
    """Bağlantının gideceği sunucuyu çözer ve iç ağ/bilgisayarın kendisi ise reddeder."""
    hata = url_bicim_hatasi(adres)
    if hata:
        raise GuvenlikHatasi(hata)
    u = urlparse(adres)
    try:
        bilgiler = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                      proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise GuvenlikHatasi(f"Sunucu adı çözülemedi: {u.hostname}")
    for bilgi in bilgiler:
        neden = _adres_yasakli_mi(ipaddress.ip_address(bilgi[4][0].split("%")[0]))
        if neden:
            raise GuvenlikHatasi(f"{u.hostname} adresine izin verilmiyor: {neden}")


class _KontrolluYonlendirme(urllib.request.HTTPRedirectHandler):
    """Her yönlendirme adımında hedefi yeniden denetler."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hedef_kontrol(urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_acici = urllib.request.build_opener(_KontrolluYonlendirme(),
                                     urllib.request.HTTPSHandler(context=SSL_BAGLAMI))


def guvenli_ac(adres, basliklar=None, zaman_asimi=12):
    """SSRF kontrollü urlopen. HTTPError / URLError / GuvenlikHatasi fırlatabilir."""
    hedef_kontrol(adres)
    istek = urllib.request.Request(adres, headers=basliklar or {})
    try:
        return _acici.open(istek, timeout=zaman_asimi)
    except urllib.error.URLError as e:
        if isinstance(e.reason, GuvenlikHatasi):
            raise e.reason
        raise


# ffmpeg/ffprobe yalnızca ağ protokolleri kullanabilsin (yerel dosya okuyamasın)
FFMPEG_PROTOKOLLERI = "http,https,tls,tcp,crypto"


# ---------------------------------------------------------------- CSRF
_GIZLI = secrets.token_bytes(32)


def csrf_jetonu():
    return hmac.new(_GIZLI, b"panel-form", hashlib.sha256).hexdigest()[:32]


def csrf_gecerli(jeton, origin, referer, host):
    if not jeton or not hmac.compare_digest(jeton, csrf_jetonu()):
        return False
    kaynak_adres = origin or referer
    if kaynak_adres:
        return urlparse(kaynak_adres).netloc == host
    return True  # Origin/Referer göndermeyen tarayıcılarda jeton yeterli
