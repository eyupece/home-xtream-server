"""
Link paneli
-----------
Telefondan / bilgisayardan linkler.txt'yi yönetmek için küçük bir web sayfası.

  GET  /ekle                  liste + ekleme formu (test sonuçlarıyla)
  POST /ekle                  link ekler, arka planda otomatik test başlatır
  GET  /ekle/duzenle?h=...    düzenleme formu
  POST /ekle/duzenle          linki günceller, yeniden test eder
  POST /ekle/sil              link siler
  POST /ekle/test             testi yeniden çalıştırır
  GET  /ekle/durum            test durumları (JSON, sayfa yoklar)

- Erişim: Xtream kullanıcı adı/şifresiyle HTTP Basic Auth
- Tüm POST'lar CSRF jetonu ve Origin/Referer kontrolü ister
- Testler arka plan thread'lerinde koşar (en fazla 2 aynı anda); HTTP sunucusu beklemez
- Test, türü kesinleştirirse ve tür elle seçilmemişse linkler.txt'ye 3. alan olarak yazar
  (uzantısız HLS adresi gibi durumlarda TV listesinde doğru biçim görünsün diye)
"""

import base64
import hashlib
import html
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import guvenlik
import kaynak

_ayar = {}
_kilit = threading.Lock()
_test_sinir = threading.Semaphore(2)
_testler = kaynak._Onbellek(600, 256)
_bekleyen = set()
_testler_kilit = threading.Lock()

MOD_ETIKET = {
    "dogrudan": "Doğrudan dosya",
    "akis": "ffmpeg akışı",
    "sayfa": "Web sayfası",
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


def _satir_coz(satir):
    s = satir.strip()
    if not s or s.startswith("#") or "|" not in s:
        return None
    alanlar = [x.strip() for x in s.split("|")]
    if len(alanlar) < 2 or not alanlar[1].lower().startswith(("http://", "https://")):
        return None
    ham = alanlar[2].lower() if len(alanlar) > 2 else ""
    zorla = ham if ham in kaynak.MODLAR else ""
    ipucu = ham.removeprefix("auto:") if ham.startswith("auto:") else ""
    adres = alanlar[1]
    if guvenlik.url_bicim_hatasi(adres):
        return None
    return {"ad": alanlar[0], "adres": adres, "zorla": zorla, "ipucu": ipucu,
            "mod": kaynak.mod_belirle(adres, zorla or ("akis" if ipucu == "hls" else ipucu)),
            "ozet": _ozet(satir)}


def linkleri_listele():
    return [l for l in map(_satir_coz, _satirlari_oku()) if l]


def _liste_surumu():
    try:
        return str(_ayar["dosya"].stat().st_mtime_ns)
    except OSError:
        return "0"


def _varsayilan_ad(adres):
    yol = urlparse(adres).path.rstrip("/")
    ad = Path(yol).stem if yol else ""
    return (ad or urlparse(adres).netloc)[:60]


def _girdi_dogrula(ad, adres, mod):
    adres = (adres or "").strip()
    ad = " ".join((ad or "").split())
    mod = (mod or "").strip().lower()
    hata = guvenlik.url_bicim_hatasi(adres)
    if hata:
        return None, hata
    if "|" in ad:
        return None, "Ad | karakteri içeremez."
    if mod and mod not in kaynak.MODLAR:
        return None, "Geçersiz tür."
    return (ad[:80] or _varsayilan_ad(adres), adres, mod), None


def _satir(ad, adres, mod):
    return f"{ad} | {adres}" + (f" | {mod}" if mod else "")


def link_ekle(ad, adres, mod):
    """Doğrulayıp linkler.txt'nin sonuna ekler. (hata, eklenen) döndürür."""
    deger, hata = _girdi_dogrula(ad, adres, mod)
    if hata:
        return hata, None
    ad, adres, mod = deger
    with _kilit:
        if any(l["adres"] == adres and l["zorla"] == mod for l in linkleri_listele()):
            return "Bu link zaten listede.", None
        satirlar = _satirlari_oku() or DOSYA_BASLIGI.rstrip("\n").splitlines()
        satirlar.append(_satir(ad, adres, mod))
        _satirlari_yaz(satirlar)
    return None, (adres, mod)


def link_guncelle(ozet, ad, adres, mod):
    deger, hata = _girdi_dogrula(ad, adres, mod)
    if hata:
        return hata, None
    ad, adres, mod = deger
    with _kilit:
        satirlar = _satirlari_oku()
        for i, s in enumerate(satirlar):
            if _satir_coz(s) and _ozet(s) == ozet:
                if any(l["adres"] == adres and l["zorla"] == mod and l["ozet"] != ozet
                       for l in linkleri_listele()):
                    return "Bu link zaten listede.", None
                satirlar[i] = _satir(ad, adres, mod)
                _satirlari_yaz(satirlar)
                return None, (adres, mod)
    return "Link bulunamadı (başka biri değiştirmiş olabilir).", None


def link_sil(ozet):
    with _kilit:
        satirlar = _satirlari_oku()
        kalan = [s for s in satirlar if not (_satir_coz(s) and _ozet(s) == ozet)]
        if len(kalan) == len(satirlar):
            return "Link bulunamadı (başka biri değiştirmiş olabilir)."
        _satirlari_yaz(kalan)
    return None


def _turu_kaydet(adres, ipucu):
    """Analiz ipucu varsayılan seçimi günceller ve satırın Xtream kimliğini korur."""
    with _kilit:
        satirlar = _satirlari_oku()
        for i, s in enumerate(satirlar):
            l = _satir_coz(s)
            if l and l["adres"] == adres and not l["zorla"] and l["ipucu"] != ipucu:
                satirlar[i] = _satir(l["ad"], adres, "auto:" + ipucu)
                _satirlari_yaz(satirlar)
                return


# ---------------------------------------------------------------- arka plan testleri
def test_baslat(adres, zorla):
    anahtar = (adres, zorla)
    with _testler_kilit:
        if anahtar in _bekleyen or len(_bekleyen) >= 32:
            return
        _bekleyen.add(anahtar)

    def _calistir():
        try:
            with _test_sinir:
                rapor = kaynak.kaynak_incele(adres, zorla, yenile=True)
                if rapor["durum"] == "tamam" and not zorla:
                    _turu_kaydet(adres, "hls" if rapor["vod"] else rapor["onerilen_mod"])
            _testler.koy(anahtar, rapor)
        finally:
            with _testler_kilit:
                _bekleyen.remove(anahtar)

    threading.Thread(target=_calistir, daemon=True).start()


def _rapor(l):
    anahtar = (l["adres"], l["zorla"])
    with _testler_kilit:
        if anahtar in _bekleyen:
            return {"durum": "calisiyor"}
    return _testler.al(anahtar)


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


def _gonder(handler, kod, govde, tur="text/html; charset=utf-8", ek_basliklar=()):
    veri = govde.encode("utf-8")
    handler.send_response(kod)
    handler.send_header("Content-Type", tur)
    handler.send_header("Content-Length", str(len(veri)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Content-Security-Policy",
                        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'")
    for k, v in ek_basliklar:
        handler.send_header(k, v)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(veri)


def _yonlendir(handler, mesaj="", hata=False):
    hedef = "/ekle" + (f"?{'hata' if hata else 'mesaj'}={quote(mesaj)}" if mesaj else "")
    handler.send_response(303)
    handler.send_header("Location", hedef)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


YOLLAR = ("/ekle", "/ekle/sil", "/ekle/test", "/ekle/duzenle", "/ekle/durum", "/ekle/baslangic")


def isle(handler, yol, p):
    """server.py'den çağrılır. Bu modülün yolu değilse False döner."""
    if yol not in YOLLAR:
        return False
    if not yetkili_mi(handler):
        _gonder(handler, 401, "<h1>Giriş gerekli</h1>",
                ek_basliklar=[("WWW-Authenticate", 'Basic realm="Ev Xtream", charset="UTF-8"')])
        return True

    if handler.command == "POST":
        if not guvenlik.csrf_gecerli(p("jeton"), handler.headers.get("Origin"),
                                     handler.headers.get("Referer"), handler.headers.get("Host", "")):
            _gonder(handler, 403, "<h1>Geçersiz form</h1><p>Sayfayı yenileyip tekrar deneyin.</p>")
            return True
        if yol == "/ekle":
            hata, eklenen = link_ekle(p("ad"), p("adres"), p("mod"))
            if eklenen:
                test_baslat(*eklenen)
            _yonlendir(handler, hata or "Eklendi, test ediliyor. TV'de listeye tekrar girince görünür.",
                       hata=bool(hata))
        elif yol == "/ekle/duzenle":
            hata, yeni = link_guncelle(p("h"), p("ad"), p("adres"), p("mod"))
            if yeni:
                test_baslat(*yeni)
            _yonlendir(handler, hata or "Güncellendi, yeniden test ediliyor.", hata=bool(hata))
        elif yol == "/ekle/sil":
            hata = link_sil(p("h"))
            _yonlendir(handler, hata or "Silindi.", hata=bool(hata))
        elif yol == "/ekle/baslangic":
            l = next((x for x in linkleri_listele() if x["ozet"] == p("h")), None)
            try:
                saniye = kaynak.sure_coz(p("baslangic"))
                sure = (_rapor(l) or {}).get("sure_sn") if l else None
                if sure and saniye >= sure:
                    raise ValueError(f"Başlangıç videonun süresinden ({_sure_metni(sure)}) uzun.")
            except ValueError as e:
                _yonlendir(handler, str(e), hata=True)
                return True
            if not l:
                _yonlendir(handler, "Link bulunamadı.", hata=True)
                return True
            kaynak.baslangic_ayarla(l["adres"], saniye)
            _yonlendir(handler, f"{l['ad']}: TV'de açınca {_sure_metni(saniye)}'dan başlayacak." if saniye
                       else f"{l['ad']}: başlangıç sıfırlandı.")
        elif yol == "/ekle/test":
            l = next((x for x in linkleri_listele() if x["ozet"] == p("h")), None)
            if l:
                test_baslat(l["adres"], l["zorla"])
            _yonlendir(handler, "Test başlatıldı." if l else "Link bulunamadı.", hata=not l)
        else:
            _yonlendir(handler)
        return True

    if yol == "/ekle/durum":
        durum = {l["ozet"]: {"calisiyor": (_rapor(l) or {}).get("durum") == "calisiyor",
                             "html": _rapor_html(_rapor(l)), "baslangic": _baslangic_html(l)}
                 for l in linkleri_listele()}
        _gonder(handler, 200, json.dumps({"surum": _liste_surumu(), "linkler": durum}, ensure_ascii=False),
                tur="application/json; charset=utf-8")
    elif yol == "/ekle/duzenle":
        l = next((x for x in linkleri_listele() if x["ozet"] == p("h")), None)
        if not l:
            _yonlendir(handler, "Link bulunamadı.", hata=True)
        else:
            _gonder(handler, 200, _duzenle_sayfasi(l))
    elif yol in ("/ekle/sil", "/ekle/test", "/ekle/baslangic"):
        _yonlendir(handler)
    else:
        _gonder(handler, 200, _sayfa(p("mesaj"), p("hata"), p("adres")))
    return True


# ---------------------------------------------------------------- sayfa
_CSS = """
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
background:#11151c;color:#e8ecf2}main{max-width:680px;margin:0 auto;padding:16px}
h1{font-size:1.3rem;margin:8px 0 16px}h2{font-size:1.05rem;margin:28px 0 10px;color:#aab4c3}
a{color:#93c5fd}form.kutu{display:grid;gap:10px;background:#1a202b;padding:14px;border-radius:12px}
label{font-size:.85rem;color:#aab4c3}input,select{width:100%;padding:12px;border-radius:8px;
border:1px solid #2c3544;background:#0f131a;color:inherit;font-size:16px}
button{padding:12px 14px;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-size:16px;font-weight:600}
.dugmeler{display:flex;gap:6px;flex-wrap:wrap}.dugmeler form{margin:0}
.k{background:transparent;border:1px solid #2c3544;color:#c7d2e3;padding:7px 11px;font-size:14px;font-weight:500}
.k.sil{color:#f87171;border-color:#4b2a2a}a.k{display:inline-block;border-radius:8px;text-decoration:none}
.bilgi,.hata{padding:10px 12px;border-radius:8px;margin-bottom:14px}.bilgi{background:#12301f;color:#86efac}
.hata{background:#3a1717;color:#fca5a5}ul{list-style:none;padding:0;margin:0;display:grid;gap:10px}
li{background:#1a202b;border-radius:10px;padding:12px}li .ad{font-weight:600}
li .adr{font-size:.8rem;color:#8b96a8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin:2px 0 6px}
.etiket{font-size:.72rem;padding:2px 8px;border-radius:99px;background:#263042;color:#c7d2e3;display:inline-block}
.rapor{font-size:.85rem;margin:8px 0;padding:8px 10px;border-radius:8px;background:#141a23}
.rapor.ok{border-left:3px solid #22c55e}.rapor.uyari{border-left:3px solid #eab308}
.rapor.kotu{border-left:3px solid #ef4444}.rapor.bekle{border-left:3px solid #64748b;color:#94a3b8}
.rapor b{color:#e8ecf2}.not{font-size:.8rem;color:#8b96a8;margin-top:22px}
.baslangic{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:0 0 8px;font-size:.85rem}
.baslangic form{display:flex;gap:6px;margin:0}.baslangic input{width:7.5em;padding:7px 9px;font-size:15px}
.bas-aktif{color:#86efac;font-weight:600}.bas-pasif{color:#8b96a8}
"""


def _sure_metni(sn):
    if not sn:
        return ""
    sn = int(sn)
    return f"{sn // 3600}:{sn % 3600 // 60:02d}:{sn % 60:02d}" if sn >= 3600 else f"{sn // 60}:{sn % 60:02d}"


def _rapor_html(r):
    e = html.escape
    if not r:
        return '<div class="rapor bekle">Henüz test edilmedi.</div>'
    if r.get("durum") == "calisiyor":
        return '<div class="rapor bekle">⏳ Test ediliyor…</div>'
    if r.get("durum") == "hata":
        return f'<div class="rapor kotu">✗ <b>Analiz başarısız.</b> {e(r.get("hata", ""))} <small>({r.get("sure")} sn)</small></div>'
    sinif = "uyari" if r.get("donusum") else "ok"
    satirlar = [f"✓ <b>{e(r.get('tur', ''))}</b>",
                f"Video: {e(r.get('video', ''))} · Ses: {e(r.get('ses', ''))}"
                + (f" · Süre: {_sure_metni(r.get('sure_sn'))}" if r.get("sure_sn") else ""),
                e(r.get("islem", ""))]
    satirlar += [f"⚠ {e(n)}" for n in r.get("notlar", [])]
    return f'<div class="rapor {sinif}">' + "<br>".join(satirlar) + f' <small>({r.get("sure")} sn)</small></div>'


def _gizli(h=None):
    return (f'<input type="hidden" name="jeton" value="{guvenlik.csrf_jetonu()}">'
            + (f'<input type="hidden" name="h" value="{h}">' if h else ""))


def _mod_secimi(secili=""):
    secenekler = [("", "Otomatik algıla"), ("dogrudan", "Doğrudan dosya (MP4/TS)"),
                  ("akis", "Akış (HLS/DASH, ffmpeg)"), ("sayfa", "Web sayfası")]
    return ('<select id="mod" name="mod">' + "".join(
        f'<option value="{d}"{" selected" if d == secili else ""}>{a}</option>' for d, a in secenekler)
        + "</select>")


_JS = """
<script>
(function(){
  var surum=document.body.dataset.surum;
  function bos(){return [].every.call(document.querySelectorAll('form.kutu input[type=url],form.kutu input[name=ad]'),
    function(i){return !i.value})}
  function yokla(){
    fetch('/ekle/durum',{credentials:'same-origin'}).then(function(r){return r.json()}).then(function(d){
      if(d.surum!==surum&&bos()){location.replace('/ekle');return}
      var devam=false;
      Object.keys(d.linkler).forEach(function(h){
        var el=document.getElementById('r-'+h); if(el) el.innerHTML=d.linkler[h].html;
        var b=document.getElementById('b-'+h);  // kullanıcı yazarken başlangıç alanına dokunma
        if(b && !b.contains(document.activeElement)) b.innerHTML=d.linkler[h].baslangic;
        if(d.linkler[h].calisiyor) devam=true;
      });
      if(devam) setTimeout(yokla,2000);
    }).catch(function(){setTimeout(yokla,5000)});
  }
  if(document.querySelector('.rapor.bekle')) setTimeout(yokla,1500);
})();
</script>"""


def _baslangic_html(l):
    """TV'nin sarmadığı akışlar (birleşik HLS, FFmpeg) için 'şuradan başlat' alanı."""
    r = _rapor(l) or {}
    if r.get("durum") != "tamam" or r.get("onerilen_mod") == "dogrudan":
        return ""  # doğrudan MP4'te TV kendisi sarar
    simdiki = kaynak.baslangic_al(l["adres"])
    durum = (f'<span class="bas-aktif">▶ TV\'de {_sure_metni(simdiki)}\'dan başlar</span>' if simdiki
             else '<span class="bas-pasif">Baştan başlar</span>')
    sifirla = (f'<form method="post" action="/ekle/baslangic">{_gizli(l["ozet"])}'
               f'<input type="hidden" name="baslangic" value="0"><button class="k">Sıfırla</button></form>'
               if simdiki else "")
    return (f'<div class="baslangic">{durum}'
            f'<form method="post" action="/ekle/baslangic">{_gizli(l["ozet"])}'
            f'<input name="baslangic" inputmode="numeric" placeholder="dk ya da dk:sn" maxlength="8" '
            f'value="{_sure_metni(simdiki) if simdiki else ""}" aria-label="Başlangıç">'
            f'<button class="k">Buradan başlat</button></form>{sifirla}</div>')


def _sayfa(mesaj="", hata="", on_adres=""):
    e = html.escape
    linkler = linkleri_listele()
    for l in linkler:  # sunucu yeniden başladıysa sonuçlar bellekten gitmiştir: arka planda yenile
        if _rapor(l) is None:
            test_baslat(l["adres"], l["zorla"])
    ogeler = "".join(
        f'<li><div class="ad">{e(l["ad"])}</div><div class="adr">{e(l["adres"])}</div>'
        f'<span class="etiket">{e(MOD_ETIKET.get(l["mod"], l["mod"]))}{" · sabit" if l["zorla"] else ""}</span>'
        f'<div id="r-{l["ozet"]}">{_rapor_html(_rapor(l))}</div>'
        f'<div id="b-{l["ozet"]}">{_baslangic_html(l)}</div>'
        f'<div class="dugmeler">'
        f'<form method="post" action="/ekle/test">{_gizli(l["ozet"])}<button class="k">Test et</button></form>'
        f'<a class="k" href="/ekle/duzenle?h={l["ozet"]}">Düzenle</a>'
        f'<form method="post" action="/ekle/sil" onsubmit="return confirm(\'Silinsin mi?\')">'
        f'{_gizli(l["ozet"])}<button class="k sil">Sil</button></form></div></li>'
        for l in reversed(linkler)
    ) or "<li>Henüz link yok.</li>"
    kutu = (f'<div class="hata">{e(hata)}</div>' if hata else "") + \
           (f'<div class="bilgi">{e(mesaj)}</div>' if mesaj else "")
    return f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Linkler · Ev Xtream</title>
<style>{_CSS}</style></head><body data-surum="{_liste_surumu()}"><main>
<h1>Ev Xtream · Linkler</h1>{kutu}
<form class="kutu" method="post" action="/ekle">{_gizli()}
<label for="adres">Video adresi: MP4, HLS, DASH ya da video içeren sayfa</label>
<input id="adres" name="adres" type="url" required placeholder="https://..." value="{e(on_adres)}" autocomplete="off">
<label for="ad">TV'de görünecek ad (boş bırakılabilir)</label>
<input id="ad" name="ad" maxlength="80" placeholder="ör. Belgesel">
<label for="mod">Tür</label>{_mod_secimi()}
<button>Ekle ve test et</button></form>
<h2>Listedekiler ({len(linkler)})</h2><ul>{ogeler}</ul>
<p class="not">Yeni linkler TV'de Xtream → <b>Linkler</b> kategorisinde, listeye tekrar girince görünür.
Test, sunucunun seçtiği aktarım yolunu gösterir. Cihazda oynatma ve sarma kullanılan TV uygulamasına bağlıdır.</p>
</main>{_JS}</body></html>"""


def _duzenle_sayfasi(l):
    e = html.escape
    return f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Düzenle · Ev Xtream</title>
<style>{_CSS}</style></head><body><main>
<h1>Linki düzenle</h1>
<form class="kutu" method="post" action="/ekle/duzenle">{_gizli(l["ozet"])}
<label for="adres">Video adresi</label>
<input id="adres" name="adres" type="url" required value="{e(l["adres"])}" autocomplete="off">
<label for="ad">TV'de görünecek ad</label>
<input id="ad" name="ad" maxlength="80" value="{e(l["ad"])}">
<label for="mod">Tür ("Otomatik" seçilirse test sonucu kaydedilir)</label>{_mod_secimi(l["zorla"])}
<button>Kaydet ve test et</button></form>
<p><a href="/ekle">← Listeye dön</a></p></main></body></html>"""
