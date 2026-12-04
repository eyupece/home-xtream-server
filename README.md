# Ev Xtream Sunucusu

Bilgisayarı, eski Smart TV'lerdeki **Xtream** uygulaması için küçük ve hafif bir medya sunucusuna çevirir:
- `Videos\Filmler` klasöründeki videolar,
- panelden ya da `linkler.txt`'den eklenen internet bağlantıları (MP4, HLS, DASH ve video içeren web sayfaları)

televizyonda "Filmler" ve canlı kanal olarak görünür. Framework, veritabanı ya da Docker yoktur.
Python standart kütüphanesi, FFmpeg, yt-dlp ve isteğe bağlı Chromium kullanır.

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
| `kaynak.py` | Kaynak tespiti, panel ve oynatma için ortak karar, FFprobe analizi ve FFmpeg süreçleri |
| `sayfa_cozucu.py` | HTML5, açık metadata, yt-dlp ve isteğe bağlı Playwright |
| `medya_ag.py` | HLS/DASH manifestleri ve FFmpeg için denetimli ağ aktarımı |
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

Başlangıç ekranı hangi araçların bulunduğunu gösterir. Uzak medya analizi için hem FFmpeg hem FFprobe PATH üzerinde olmalıdır.

Dinamik sayfaları da çözmek için sunucuyu çalıştıracağınız Python ortamında Chromium'u kurun:

```powershell
py -m pip install -U playwright
py -m playwright install chromium
```

`ayarlar.json` içinde `"playwright": true` ayarlayıp sunucuyu yeniden başlatın. Tarayıcı, daha hafif çözücüler adres bulamadığında açılır. Çözümleme başına geçici tarayıcı oturumu kullanılır ve iş bitince kapatılır.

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
| `maks_yukseklik` | `1080` | Uzak kaynaklar için üst sınır. `720` seçildiğinde daha yüksek video 720p'ye küçültülür |
| `playwright` | `false` | HTML ve yt-dlp ile çözülemeyen dinamik sayfalarda Chromium kullanır |
| `hls_vod_sarma` | `false` | Uyumlu sonlu HLS kaynaklarını Filmler listesinde `.m3u8` olarak sunar |
| `yerel_ag_kaynaklari` | `false` | Linkler ev ağındaki cihazlara (NAS vb.) gidebilsin mi |
| `izinli_istemci_aglari` | özel IP aralıkları | Sunucuya bağlanabilecek cihazlar |

Ayar değişikliği için sunucuyu yeniden başlatın.

## Link paneli

Telefondan veya bilgisayardan sunucu adresini açın (ör. `http://192.168.1.4`). Giriş bilgileri Xtream ile aynıdır.

- Video sayfasını, doğrudan MP4 bağlantısını veya HLS/DASH manifest adresini ekleyin. Ad ve tür isteğe bağlıdır. Aynı adresler `linkler.txt` üzerinden `Ad | https://…` biçiminde de eklenebilir.
- Panel; türü, kodekleri, süreyi ve sunucunun seçtiği aktarım yolunu gösterir. Oynatma ve sarma TV uygulamasına ve kaynağın erişilebilirliğine bağlıdır.
- Otomatik analiz sonucu `auto:dogrudan`, `auto:akis`, `auto:sayfa` veya `auto:hls` olarak saklanır. Bu bilgi liste ve HEAD yanıtlarına yardımcı olur. Oynatma güncel analize dayanır. Eski satırlardaki `dogrudan`, `akis` ve `sayfa` değerleri manuel seçim olarak okunur.
- Her link için Düzenle, Sil ve Test et kullanılabilir. Sunucu aynı anda en fazla iki panel analizi çalıştırır.

## Kaynak çözümleme ve oynatma

Sunucu HTTP içerik türü ve dosya imzasıyla uzantısız MP4, HLS ve DASH kaynaklarını tanır. FFprobe kapsayıcıyı ve kodekleri inceler. Panel ve oynatma aynı planı kullanır.

| Yol | Davranış |
|---|---|
| Uyumlu MP4 ve MPEG-TS dosyası | H.264 ve AAC ile doğrudan aktarım. GET isteğinin Range başlığı kaynağa iletilir ve kaynak desteklerse `206` döner. Çok kanallı AAC, mevcut doğrudan oynatma yolunda korunur |
| HLS, DASH ve dönüşüm gereken video | FFmpeg, varsayılan olarak düşük kaynak tüketimli MPEG-TS akışı üretir. Uyumlu H.264 ve AAC stereo kopyalanır. Gerekirse H.264 ve AAC stereo dönüşümü uygulanır |
| Web sayfası | Belgelenmiş sağlayıcı API'si varsa ilgili çözücü, ardından HTML5/metadata, yt-dlp ve etkinse Playwright denenir. Açık medya adresi mevcut FFmpeg akışına aktarılır |

Yerel dosyalarda da tek bayt aralığı, açık uçlu aralık ve sondan aralık desteklenir. Bozuk ya da çoklu aralık başlıkları normal tam yanıt alabilir. Geçerli ancak karşılanamayan istek `416` döner. Doğrudan uzak dosya için HEAD, kaynağa HEAD olarak gider. Akış ve HLS VOD için HEAD, FFmpeg başlatmadan beklenen içerik türünü döndürür.

### Sayfalar, belgelenmiş API'ler ve Blob

HTML çözücüsü `<video src>`, `<video><source>`, açık Open Graph video alanları ve JSON-LD `VideoObject.contentUrl` adreslerini okur. Belgelenmiş, anonim sağlayıcı API'leri için `kaynak.SAGLAYICI_COZUCULERI` sözlüğüne alan adı ve bir fonksiyon eklenebilir. Fonksiyon `guvenlik.guvenli_ac` üzerinden belgelenmiş uç noktayı çağırır ve açık medya URL'lerini döndürür. Sunucu adayları yeniden doğrular.

Playwright, JavaScript'in oluşturduğu HTML5 video öğelerini ve ilgili sayfanın sunduğu MP4, WebM, HLS veya DASH yanıtlarını değerlendirir. Blob, tarayıcı oturumuna bağlıdır. Örneğin sayfa herkese açık bir MP4'ü indirip Blob oluşturuyorsa sunucu MP4'ün HTTP adresini oynatır. Chromium her aramada sınırlı süre, istek ve veri bütçesiyle çalışır. Tarayıcı profili ve oturum çerezleri aktarılmaz. DRM, anahtarlı HLS ve oturum gerektiren kaynaklar bu akışın dışındadır. [Blob nesne adresleri](https://developer.mozilla.org/en-US/docs/Web/API/URL/createObjectURL_static) · [Playwright ağ belgeleri](https://playwright.dev/python/docs/network)

Yalnız tarayıcıdaki `MediaSource` oturumunda bulunan, açık bir medya adresi olmayan video için sayfayı bilgisayarınızda açın ve izin varsa HDMI, Windows `Win+K` ile Miracast veya Chrome sekme aktarımını kullanın. Miracast ve Google Cast, uyumlu TV ya da adaptör ister. Chrome'da sekme aktarımını seçmek sesi de hedefe verebilir. Xtream üzerinden sürekli ekran ve ses kodlama, açık bir yakalama oturumu ve ayrı cihaz doğrulaması gerektirir. [Windows ekran yansıtma](https://support.microsoft.com/en-us/windows/hardware/display-graphics/screen-mirroring-and-projecting-to-your-pc-or-wireless-display) · [Chrome sekme aktarımı](https://support.google.com/chrome/answer/3228332)

### HLS VOD sarma

`"hls_vod_sarma": true` ayarlayın, sunucuyu yeniden başlatın ve filmi panelde Otomatik türüyle test edin. Uyumlu sonlu kaynak Filmler listesinde `.m3u8` olarak görünür. Sonlu medya listesi `#EXT-X-ENDLIST` ile belirlenir. Uygun ana listede seçilen varyant çözünürlük sınırına uymalı ve sesini aynı medya listesinde taşımalıdır. Video H.264, ses varsa AAC stereo olmalıdır.

Sunucu oynatma listesini kendi segment adresleriyle sunar. İstemci ileri veya geri sararken gereken segmenti doğrudan ister. `EXT-X-BYTERANGE` için aynı medya nesnesi aynı yerel adresi korur ve HTTP Range kaynağa iletilir. İstemci ilk segmentten başlayabilir. Segmentler diske yazılmaz. Diskte sarmalı tek video dosyası hazırlamak tam bir dosya ve indeks üreteceği için başlangıcı geciktirir ve ek alan ister. [HLS standardı](https://www.rfc-editor.org/rfc/rfc8216.html) · [HTTP Range](https://www.rfc-editor.org/rfc/rfc9110.html#name-range-requests)

Canlı HLS ve dönüşüm gereken kaynaklar MPEG-TS kullanır. Xtream'in Canlı bölümündeki MPEG-TS yolu kullanılmaya devam eder.

**Next Star / NSPlayer/9.0'da sonuç:** Liste `.m3u8` bildirse de TV'deki Xtream uygulaması filmi `.ts` olarak istiyor; `.m3u8` yolu bu cihazda kullanılmıyor. Bu TV için aşağıdaki birleştirme yolu geçerlidir.

### Sonlu HLS: tek TS dosyası olarak birleştirme (ayar gerektirmez)
TV `/movie/...ts` istediğinde, kaynak sonlu bir HLS ise (`#EXT-X-ENDLIST`), parçaları MPEG-TS ise ve
H.264/AAC kopyalanabiliyorsa, parçalar uç uca eklenip **boyutu belli tek bir TS dosyası** olarak sunulur:

- Parça boyutları ilk seferde öğrenilir (`EXT-X-BYTERANGE` varsa listeden, yoksa paralel HEAD istekleriyle) ve 6 saat önbellekte tutulur. Panel testi bunu önceden yapar.
- TV'nin `Range` isteği (bayt konumu) ilgili parçaya ve parça içi konuma çevrilir: **ileri/geri sarma çalışır**. FFmpeg ve yeniden kodlama yoktur.
- Sarma bayt konumuna göre olduğu için hedef zaman yaklaşıktır.
- Uygun olmayan listeler (fMP4 parçalar / `#EXT-X-MAP`, `#EXT-X-DISCONTINUITY`, şifreli, canlı) FFmpeg MPEG-TS akışını kullanır; Canlı bölümü her zaman FFmpeg akışıdır.

**TV'de sonuç:** Toplam süre ve ilerleme çubuğu doğru görünür, ancak NSPlayer TS dosyalarında sarma tuşuyla
sunucudan yeni konum istemiyor; yalnızca önbelleğinde ~20 sn ileri atlıyor. Gerçek sarma için başlangıç
konumunu panelden seçin.

### Panelden başlangıç seçme ("Buradan başlat")
TV'nin sarmadığı akışlarda (birleşik HLS, FFmpeg ile akan DASH/HLS/dönüştürülen dosyalar) panelde her linkin
altında bir başlangıç alanı bulunur. `15` (dakika), `15:30` (dk:sn) veya `1:05:00` (sa:dk:sn) yazıp
**Buradan başlat**'a basın; TV'de bir sonraki açılış o konumdan başlar.

- Birleşik HLS: başlangıcı içeren parçadan itibaren yeni bir TS dosyası sunulur (FFmpeg yok, parça hassasiyetinde).
- FFmpeg akışı: girdi tarafında `-ss` ile atlanır (kopyada en yakın önceki anahtar kareden).
- Doğrudan MP4'te alan gösterilmez; TV kendisi sarar.
- Ayar bellekte tutulur; **Sıfırla** ile ya da sunucu yeniden başlayınca kalkar.

## Güvenlik ve kaynak sınırları

- Sunucu yalnızca `izinli_istemci_aglari` içindeki cihazlara hizmet verir. Panel Basic Auth, form jetonu ve varsa Origin/Referer denetimi kullanır.
- Uzak bağlantılar, yönlendirmeler ve HLS/DASH alt kaynakları aynı çıkış denetiminden geçer. DNS yanıtındaki bütün adresler kontrol edilir ve bağlantı denetlenen IP'ye kurulur. HTTPS sertifikası orijinal sunucu adıyla doğrulanır. Özel LAN kaynakları yalnız `yerel_ag_kaynaklari` açıkken erişilebilir. Loopback ve link-local her zaman kapalıdır. Playwright ve yt-dlp herkese açık adreslerle çalışır.
- FFmpeg ve FFprobe, süreç içindeki loopback aktarıcısı üzerinden yalnız izinli medya biçimlerine erişir. HLS/DASH alt adresleri aktarıcıya yönlendirilir. Şifreli manifestler ve karmaşık dış referans profilleri hata verir. HLS VOD segment adresleri istemci IP'sine bağlı kısa süreli oturumla sunulur.
- Geçici bağlantı ve belirli HTTP hatalarında GET/HEAD isteği bir kez daha denenir. Okuma zaman aşımı, FFprobe için 30 sn süreç sınırı ve FFmpeg ilk verisi için 45 sn sınır uygulanır. Aynı istemci aynı yayını yeniden açarsa önceki FFmpeg süreci sonlandırılır. Hata kaydı yalnız stderr'in son 8 KiB'ından üretilir. Analiz ve oturum önbellekleri süre ve kapasiteyle sınırlandırılır.
- Bağlantı şifrelenmemiş HTTP'dir. Ev ağında kullanın. İstek günlüklerinde giriş bilgileri ve bilinen imza parametreleri maskelenir.

## TV uyumluluğu (Next, oynatıcı: NSPlayer/9.0), denenerek doğrulandı
- ✅ MP4 (H.264 + AAC), HTTP Range ile
- ✅ MPEG-TS (H.264 Main/High + AAC stereo), hem dosya hem uzunluğu bilinmeyen canlı akış, 1080p'ye kadar
- ❔ DLNA: doğrulanmadı (Windows medya akışı listesinde TV görünmedi)
- TV, film adresini `direct_source` alanından değil, sunucu adresi + ID'den kendisi kurar; 10 haneli ID'lerde oynatmadı (7 haneye düşürüldü).

## Uç noktalar
- `/player_api.php`: giriş, VOD ve canlı kategoriler/listeler
- `/movie/<k>/<s>/<id>.<uzantı>`, `/live/<k>/<s>/<id>.<uzantı>`: oynatma
- `/get.php`: M3U listesi
- `/ekle`, `/ekle/duzenle`, `/ekle/test`, `/ekle/sil`, `/ekle/durum`, `/ekle/baslangic`: link paneli (`/` buraya yönlenir)
- `/test-akis.ts`: TS uyumluluk testi (uzunluksuz akış)

## Sorun giderme
`istekler.log` her isteği, seçilen modu, ffmpeg özetini (`video h264 720p kopya, ses aac kopya` gibi) ve hataları içerir.
Panel test sonucu çoğu sorunun sebebini doğrudan gösterir.
- `Güvenlik: ... izin verilmiyor`: link iç ağa gidiyor (NAS için `yerel_ag_kaynaklari: true`)
- `!!! yerel ag disindan istek reddedildi`: cihaz `izinli_istemci_aglari` dışında
- `Geçersiz form` (403): panel sayfasını yenileyip tekrar deneyin
- TV bağlanamıyor: aynı ağ, Windows ağ profili **Özel**, güvenlik duvarı izni
- IP değişti: modemden bilgisayara sabit IP (DHCP rezervasyonu) ver
- Dinamik sayfa çözülemiyorsa `playwright` ayarını ve Chromium kurulumunu kontrol edin.
- Eski TV `.m3u8` oynatmazsa `hls_vod_sarma` ayarı kapalıyken aynı bağlantıyı MPEG-TS olarak açın.

## Testler

```powershell
py -m unittest discover -s tests -v
$env:XTREAM_ACIK_VIDEO = "1"
py -m unittest discover -s tests -v
```

FFmpeg ve FFprobe varsa entegrasyon testleri kontrollü bir HTTP kaynağında MP4, HLS ve DASH üretir. Chromium kurulumu, dinamik HTML5 ve Blob testini etkinleştirir. `XTREAM_ACIK_VIDEO=1` ayrıca MDN'nin herkese açık CC0 `flower.mp4` örneğini uzak MP4 Range, Chromium Blob çözümleme ve HLS VOD segmenti için kullanır. Test kaynakları geçici dizinlerde tutulur. [MDN video örneği](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/video)
