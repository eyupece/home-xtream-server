# Ev Xtream Sunucusu

Bilgisayarı, eski Smart TV'lerdeki **Xtream** uygulaması için küçük ve hafif bir medya sunucusuna çevirir:
- `Videos\Filmler` klasöründeki videolar,
- panelden ya da `linkler.txt`'den eklenen internet bağlantıları (MP4, HLS, DASH ve video içeren web sayfaları)

televizyonda "Filmler" ve canlı kanal olarak görünür. Framework, veritabanı ya da Docker yoktur; sadece
Python standart kütüphanesi, FFmpeg ve yt-dlp.

## Klasör yapısı
Sunucu varsayılan olarak kendi klasörünün bir üstündeki `Filmler` klasörünü tarar:
```
Videos\
├── Filmler\          <- videolar (alt klasörler = kategori)
└── xtream-sunucu\    <- bu depo
```

## Dosyalar
| Dosya | Görevi |
|---|---|
| `server.py` | HTTP sunucusu, Xtream API'si, yerel dosya sunumu, doğrudan link proxy'si |
| `kaynak.py` | Kaynak katmanı: tür tespiti, yt-dlp ile sayfa çözme, ffprobe ile kodek analizi, ffmpeg ile TS'e paketleme |
| `panel.py` | Link paneli (`/ekle`): ekle, test et, düzenle, sil |
| `guvenlik.py` | Ayarlar, yerel ağ kısıtı, URL/SSRF kontrolü, log maskeleme, CSRF |
| `ayarlar.json` | Kişisel ayarlar (ilk çalıştırmada oluşur, depoya girmez). Örnek: `ayarlar.ornek.json` |
| `linkler.txt` | İnternet bağlantıları (depoya girmez). Örnek: `linkler.ornek.txt` |
| `baslat.bat` | Çift tıklayıp başlatmak için |
| `istekler.log` | İstekler ve hatalar (şifre ve token'lar maskelenir) |

## Gereksinimler
- Python 3.10+
- `py -m pip install -U certifi "yt-dlp[default]"`
- FFmpeg: `winget install --id Gyan.FFmpeg -e` (normal, yönetici olmayan PowerShell'de)

Başlangıç ekranı hangi araçların bulunduğunu gösterir.

## Kullanım
1. `baslat.bat` ile başlat. İlk açılışta güvenlik duvarına **Özel ağ** izni ver.
2. TV'de Gereçler → Xtream: sunucu `192.168.1.4` (pencerede yazan), kullanıcı adı ve şifre `ayarlar.json`'dakiler.
3. Filmleri `Videos\Filmler`'e koy. Linkleri telefondan panelle ekle.

## Ayarlar (`ayarlar.json`)
| Ayar | Varsayılan | Açıklama |
|---|---|---|
| `kullanici`, `sifre` | `eyup`, `1234` | Xtream ve panel girişi. **Şifreyi değiştirin**, ardından TV'deki Xtream girişini güncelleyin |
| `port`, `yedek_port` | `80`, `8000` | 80 doluysa yedek port kullanılır |
| `film_klasoru` | boş | Boşsa `..\Filmler` |
| `maks_yukseklik` | `1080` | HLS/DASH/sayfa için en yüksek çözünürlük. Ağ zayıfsa `720` |
| `yerel_ag_kaynaklari` | `false` | Linkler ev ağındaki cihazlara (NAS vb.) gidebilsin mi |
| `izinli_istemci_aglari` | özel IP aralıkları | Sunucuya bağlanabilecek cihazlar |

Ayar değişikliği için sunucuyu yeniden başlatın.

## Link paneli
Telefonda sunucu adresini aç (ör. `http://192.168.1.4`), panel açılır. Giriş bilgileri Xtream ile aynıdır.

- **Ekle**: adresi yapıştır; ad ve tür isteğe bağlı. Eklenen link arka planda otomatik test edilir.
- **Test sonucu**: tür, video (kodek, profil, çözünürlük), ses, süre ve TV'de nasıl oynatılacağı.
  - 🟢 Doğrudan oynar, dönüşüm yok, ileri/geri sarma var
  - 🟡 ffmpeg ile oynar (kopya ya da dönüşüm); sarma yok
  - 🔴 Oynatılamaz: sebep anlaşılır bir mesajla yazılır (404, 403, DRM, desteklenmeyen sayfa…)
- **Tür otomatik kaydedilir**: test, adresin göründüğünden farklı bir tür olduğunu bulursa (uzantısız HLS,
  TV'nin oynatamadığı kodekle `.mp4`, `.mkv` gibi) bunu `linkler.txt`'ye 3. alan olarak yazar (panelde "sabit").
- **Düzenle / Sil / Test et** her linkte. Testler arka planda koşar (en fazla 2 aynı anda); sunucu ve sayfa beklemez.

## Tür tespiti ve oynatma
Tespit uzantıya bağlı değildir: kaynağın ilk birkaç KB'ı okunur (`Content-Type` + dosya imzası:
MP4 `ftyp`, TS senkron baytı, `#EXTM3U`, `<MPD`, Matroska, AVI, FLV, HTML), ardından ffprobe ile kodekler incelenir.

| Mod | Ne zaman | Nasıl iletilir |
|---|---|---|
| `dogrudan` | MP4/TS + H.264 + AAC stereo | Olduğu gibi proxy; **sarma çalışır**, CPU ~0 |
| `akis` | HLS, DASH ya da TV'ye uymayan dosya (HEVC, MKV, 5.1 ses…) | ffmpeg ile MPEG-TS; H.264/AAC **kopyalanır** (CPU %1-3), değilse dönüştürülür |
| `sayfa` | Video içeren web sayfası | yt-dlp sitenin sunduğu yayın bilgisini okur, sonra `akis` |

- Diske hiçbir şey yazılmaz; video indirilmeden, akarken oynar.
- `maks_yukseklik` üstü varyantlar seçilmez; dönüşümde küçültülür.
- `akis`/`sayfa` modunda **ileri/geri sarma yoktur** (TV'ye uzunluğu bilinmeyen akış gider).
- Kaynak 45 sn içinde veri vermezse ffmpeg kapatılır; ağ okumaları 15 sn'de zaman aşımına uğrar.
- TV bağlantıyı kapatınca, aynı yayın yeniden istenince ve sunucu kapanınca ffmpeg süreçleri sonlandırılır.
- HEAD isteklerinde kaynağa gidilmez, ffmpeg başlatılmaz.

### Sınırlar
- **DRM'li ve erişim korumalı kaynaklar aktarılmaz.**
- **Blob URL'leri** tarayıcı sekmesinin içindeki bellek nesneleridir; aktarılamaz. Arkasındaki yayın, sayfanın
  sunduğu bilgiden yt-dlp ile bulunabiliyorsa `sayfa` modu çalışır. Bulunamıyorsa video yalnızca tarayıcıda
  oynayacak şekilde sunulmuştur; bu durumda en düşük maliyetli yol bilgisayarı TV'ye **HDMI** ile bağlamaktır.
- Sayfanın ağ trafiğini izleyip yayın adresini yakalayan bir tarayıcı (Playwright vb.) çözümleyicisi bilinçli olarak
  eklenmemiştir. yt-dlp'nin desteklemediği izinli bir kaynak için, o kaynağın belgelenmiş API'sini kullanan
  küçük bir çözümleyici `kaynak.py`'ye eklenebilir.

## Güvenlik
- Sunucu yalnızca `izinli_istemci_aglari`'ndaki cihazlara hizmet verir; panel ve Xtream aynı şifreyle korunur.
- Panel formları CSRF jetonu ve Origin/Referer kontrolü ister.
- **SSRF**: Linkler (ve yönlendirmelerin her adımı) bilgisayarın kendisine, loopback/link-local adreslere ve
  varsayılan olarak ev ağına gidemez. ffmpeg/ffprobe yalnızca ağ protokollerini kullanabilir (yerel dosya okuyamaz).
  Not: HLS/DASH listelerinin içindeki parça adresleri ffmpeg tarafından açılır; bunlar tek tek denetlenmez.
- Loglarda şifre, `token`/`sig`/`X-Amz-*` gibi imzalı bağlantı parametreleri ve `/movie/<k>/<şifre>/` yolları maskelenir.
- Bağlantı şifrelenmemiş HTTP'dir; yalnızca ev ağında kullanın.

## TV uyumluluğu (Next, oynatıcı: NSPlayer/9.0), denenerek doğrulandı
- ✅ MP4 (H.264 + AAC), HTTP Range ile
- ✅ MPEG-TS (H.264 Main/High + AAC stereo), hem dosya hem uzunluğu bilinmeyen canlı akış, 1080p'ye kadar
- ❔ DLNA: doğrulanmadı (Windows medya akışı listesinde TV görünmedi)
- TV, film adresini `direct_source` alanından değil, sunucu adresi + ID'den kendisi kurar; 10 haneli ID'lerde oynatmadı (7 haneye düşürüldü).

## Uç noktalar
- `/player_api.php`: giriş, VOD ve canlı kategoriler/listeler
- `/movie/<k>/<s>/<id>.<uzantı>`, `/live/<k>/<s>/<id>.<uzantı>`: oynatma
- `/get.php`: M3U listesi
- `/ekle`, `/ekle/duzenle`, `/ekle/test`, `/ekle/sil`, `/ekle/durum`: link paneli (`/` buraya yönlenir)
- `/test-akis.ts`: TS uyumluluk testi (uzunluksuz akış)

## Sorun giderme
`istekler.log` her isteği, seçilen modu, ffmpeg özetini (`video h264 720p kopya, ses aac kopya` gibi) ve hataları içerir.
Panel test sonucu çoğu sorunun sebebini doğrudan gösterir.
- `Güvenlik: ... izin verilmiyor`: link iç ağa gidiyor (NAS için `yerel_ag_kaynaklari: true`)
- `!!! yerel ag disindan istek reddedildi`: cihaz `izinli_istemci_aglari` dışında
- `Geçersiz form` (403): panel sayfasını yenileyip tekrar deneyin
- TV bağlanamıyor: aynı ağ, Windows ağ profili **Özel**, güvenlik duvarı izni
- IP değişti: modemden bilgisayara sabit IP (DHCP rezervasyonu) ver
- Kaynağa bağlantı kurulamazsa sunucu 3 kez dener (`baglanti denemesi n/3`). Yönlendirilen kaynaklarda son adres
  10 dk önbellekte tutulur, böylece her sarma tek bağlantıyla yapılır.
