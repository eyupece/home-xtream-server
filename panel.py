"""
Link paneli
-----------
Telefondan linkler.txt'yi yönetmek için küçük bir web sayfası: /ekle

  GET  /ekle            liste + ekleme formu
  POST /ekle            yeni link ekler        (ad, adres, mod)
  POST /ekle/sil        link siler             (h = satırın özeti)

Erişim, Xtream ile aynı kullanıcı adı ve şifreyle (HTTP Basic Auth) korunur.
Dışarıdan hiçbir kaynak (CSS, JS, font) yüklenmez.
"""

import base64
import hashlib
import html
import os
import threading
from pathlib import Path
from urllib.parse import urlparse

import kaynak

_ayar = {}
_kilit = threading.Lock()

MOD_ETIKET = {
    "dogrudan": "Doğrudan (sarma var)",
    "akis": "HLS / DASH akışı",
    "sayfa": "Web sayfası (yt-dlp)",
}
DOSYA_BASLIGI = (
    "# Her satır:  Görünecek ad | adres            (isteğe bağlı 3. alan: dogrudan / akis / sayfa)\n"
    "# Başında # olan satırlar yok sayılır. Telefondan yönetmek için: http://<sunucu>/ekle\n"
)


def ayarla(link_dosyasi, kullanici, sifre):
    _ayar.update(dosya=Path(link_dosyasi), kullanici=kullanici, sifre=sifre)


# ---------------------------------------------------------------- dosya işlemleri
def _ozet(satir):
    return hashlib.sha1(satir.strip().encode("utf-8")).hexdigest()[:12]


def _satirlari_oku():
    dosya = _ayar["dosya"]
    if not dosya.exists():
        return []
    return dosya.read_text(encoding="utf-8-sig").splitlines()


def _satirlari_yaz(satirlar):
    """Önce geçici dosyaya yazıp sonra yerine koyar: yazma yarıda kalırsa liste bozulmaz."""
    dosya = _ayar["dosya"]
    gecici = dosya.with_suffix(".txt.tmp")
    gecici.write_text("\n".join(satirlar).rstrip("\n") + "\n", encoding="utf-8")
    os.replace(gecici, dosya)


def linkleri_listele():
    sonuc = []
    for satir in _satirlari_oku():
        s = satir.strip()
        if not s or s.startswith("#") or "|" not in s:
            continue
        alanlar = [x.strip() for x in s.split("|")]
        if len(alanlar) < 2 or not alanlar[1].lower().startswith(("http://", "https://")):
            continue
        zorla = alanlar[2] if len(alanlar) > 2 else ""
        sonuc.append({"ad": alanlar[0], "adres": alanlar[1], "zorla": zorla,
                      "mod": kaynak.mod_belirle(alanlar[1], zorla), "ozet": _ozet(satir)})
    return sonuc


def _varsayilan_ad(adres):
    yol = urlparse(adres).path.rstrip("/")
    ad = Path(yol).stem if yol else ""
    return (ad or urlparse(adres).netloc)[:60]


def link_ekle(ad, adres, mod):
    """Doğrulayıp linkler.txt'nin sonuna ekler. Hata varsa açıklama döndürür."""
    adres = (adres or "").strip()
    ad = " ".join((ad or "").split())
    mod = (mod or "").strip().lower()
    if not adres.lower().startswith(("http://", "https://")):
        return "Adres http:// veya https:// ile başlamalı."
    if any(c in adres for c in "| \t\r\n"):
        return "Adres boşluk veya | karakteri içeremez."
    if len(adres) > 2000:
        return "Adres çok uzun."
    if "|" in ad:
        return "Ad | karakteri içeremez."
    if mod and mod not in kaynak.MODLAR:
        return "Geçersiz mod."
    ad = ad[:80] or _varsayilan_ad(adres)
    satir = f"{ad} | {adres}" + (f" | {mod}" if mod else "")
    with _kilit:
        if any(l["adres"] == adres and l["zorla"].lower() == mod for l in linkleri_listele()):
            return "Bu link zaten listede."
        satirlar = _satirlari_oku() or DOSYA_BASLIGI.rstrip("\n").splitlines()
        satirlar.append(satir)
        _satirlari_yaz(satirlar)
    return None


def link_sil(ozet):
    with _kilit:
        satirlar = _satirlari_oku()
        kalan = [s for s in satirlar
                 if s.strip().startswith("#") or not s.strip() or _ozet(s) != ozet]
        if len(kalan) == len(satirlar):
            return "Link bulunamadı (başka biri değiştirmiş olabilir)."
        _satirlari_yaz(kalan)
    return None


# ---------------------------------------------------------------- HTTP
def yetkili_mi(handler):
    deger = handler.headers.get("Authorization", "")
    if not deger.startswith("Basic "):
        return False
    try:
        k, _, s = base64.b64decode(deger[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    return k == _ayar["kullanici"] and s == _ayar["sifre"]


def _gonder(handler, kod, govde, ek_basliklar=()):
    veri = govde.encode("utf-8")
    handler.send_response(kod)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(veri)))
    handler.send_header("Cache-Control", "no-store")
    for k, v in ek_basliklar:
        handler.send_header(k, v)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(veri)


def _yonlendir(handler, mesaj="", hata=False):
    from urllib.parse import quote
    hedef = "/ekle" + (f"?{'hata' if hata else 'mesaj'}={quote(mesaj)}" if mesaj else "")
    handler.send_response(303)
    handler.send_header("Location", hedef)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def isle(handler, yol, p):
    """server.py'den çağrılır. Bu modülün yolu değilse False döner."""
    if yol not in ("/ekle", "/ekle/sil"):
        return False
    if not yetkili_mi(handler):
        _gonder(handler, 401, "<h1>Giriş gerekli</h1>",
                [("WWW-Authenticate", 'Basic realm="Ev Xtream", charset="UTF-8"')])
        return True
    if handler.command == "POST":
        if yol == "/ekle":
            hata = link_ekle(p("ad"), p("adres"), p("mod"))
            _yonlendir(handler, hata or "Eklendi. TV'de listeye tekrar girince görünür.", hata=bool(hata))
        else:
            hata = link_sil(p("h"))
            _yonlendir(handler, hata or "Silindi.", hata=bool(hata))
        return True
    if yol == "/ekle/sil":
        _yonlendir(handler)
        return True
    _gonder(handler, 200, _sayfa(p("mesaj"), p("hata"), p("adres")))
    return True


# ---------------------------------------------------------------- sayfa
_CSS = """
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
background:#11151c;color:#e8ecf2}main{max-width:640px;margin:0 auto;padding:16px}
h1{font-size:1.3rem;margin:8px 0 16px}h2{font-size:1.05rem;margin:28px 0 10px;color:#aab4c3}
form.ekle{display:grid;gap:10px;background:#1a202b;padding:14px;border-radius:12px}
label{font-size:.85rem;color:#aab4c3}input,select{width:100%;padding:12px;border-radius:8px;
border:1px solid #2c3544;background:#0f131a;color:inherit;font-size:16px}
button{padding:12px 14px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:16px;font-weight:600}
button.sil{background:transparent;color:#f87171;border:1px solid #4b2a2a;padding:8px 12px;font-size:14px}
.bilgi,.hata{padding:10px 12px;border-radius:8px;margin-bottom:14px}.bilgi{background:#12301f;color:#86efac}
.hata{background:#3a1717;color:#fca5a5}ul{list-style:none;padding:0;margin:0;display:grid;gap:8px}
li{background:#1a202b;border-radius:10px;padding:10px 12px;display:flex;gap:10px;align-items:center}
li .m{flex:1;min-width:0}li .ad{font-weight:600}li .adr{font-size:.8rem;color:#8b96a8;
overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.etiket{font-size:.72rem;padding:2px 8px;
border-radius:99px;background:#263042;color:#c7d2e3;display:inline-block;margin-top:4px}
.not{font-size:.8rem;color:#8b96a8;margin-top:22px}
"""


def _sayfa(mesaj="", hata="", on_adres=""):
    e = html.escape
    linkler = linkleri_listele()
    ogeler = "".join(
        f'<li><div class="m"><div class="ad">{e(l["ad"])}</div>'
        f'<div class="adr">{e(l["adres"])}</div>'
        f'<span class="etiket">{e(MOD_ETIKET.get(l["mod"], l["mod"]))}'
        f'{" (elle)" if l["zorla"] else ""}</span></div>'
        f'<form method="post" action="/ekle/sil" onsubmit="return confirm(\'Silinsin mi?\')">'
        f'<input type="hidden" name="h" value="{l["ozet"]}"><button class="sil">Sil</button></form></li>'
        for l in reversed(linkler)
    ) or "<li>Henüz link yok.</li>"
    kutu = (f'<div class="hata">{e(hata)}</div>' if hata else "") + \
           (f'<div class="bilgi">{e(mesaj)}</div>' if mesaj else "")
    return f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Link ekle · Ev Xtream</title>
<style>{_CSS}</style></head><body><main>
<h1>Ev Xtream · Linkler</h1>{kutu}
<form class="ekle" method="post" action="/ekle">
<label for="adres">Video adresi (MP4, HLS, DASH ya da video içeren sayfa)</label>
<input id="adres" name="adres" type="url" required placeholder="https://..." value="{e(on_adres)}" autocomplete="off">
<label for="ad">TV'de görünecek ad (boş bırakılabilir)</label>
<input id="ad" name="ad" maxlength="80" placeholder="ör. Belgesel">
<label for="mod">Tür</label>
<select id="mod" name="mod"><option value="">Otomatik algıla</option>
<option value="dogrudan">Doğrudan dosya</option><option value="akis">HLS / DASH akışı</option>
<option value="sayfa">Web sayfası</option></select>
<button>Ekle</button></form>
<h2>Listedekiler ({len(linkler)})</h2><ul>{ogeler}</ul>
<p class="not">Yeni linkler TV'de Xtream → <b>Linkler</b> kategorisinde, listeye tekrar girince görünür.
Sunucuyu yeniden başlatmak gerekmez.</p>
</main></body></html>"""
