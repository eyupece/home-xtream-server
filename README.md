# Ev Xtream Sunucusu

Bilgisayarı, televizyondaki **Xtream** uygulaması için bir medya sunucusuna çevirir:
- `Videos\Filmler` klasöründeki videolar,
- `linkler.txt` içindeki internet bağlantıları (MP4, HLS, DASH ve video içeren web sayfaları)

televizyonda "Filmler" ve canlı kanal olarak görünür.

## Klasör yapısı
Sunucu, kendi klasörünün bir üstündeki `Filmler` klasörünü tarar:
```
Videos\
├── Filmler\          <- videolar (alt klasörler = kategori)
└── xtream-sunucu\    <- bu depo
```

## Dosyalar
| Dosya | Görevi |
|---|---|
| `server.py` | Xtream API'si, yerel dosya sunumu, doğrudan link proxy'si |
| `panel.py` | Telefondan link ekleme/silme sayfası (`/ekle`) |
| `kaynak.py` | Kaynak katmanı: link türünü belirleme, yt-dlp ile sayfa çözme, ffmpeg ile TS'e paketleme |
| `linkler.txt` | İnternet bağlantıları |
| `baslat.bat` | Çift tıklayıp başlatmak için |
| `istekler.log` | TV'den gelen istekler ve hatalar (sorun gidermek için) |

## Gereksinimler
- Python 3.10+
- `py -m pip install -U certifi "yt-dlp[default]"`
- FFmpeg: `winget install --id Gyan.FFmpeg -e` (normal, yönetici olmayan PowerShell'de)

Başlangıç ekranı hangi araçların bulunduğunu gösterir.

## Kullanım
1. `baslat.bat` ile başlat. İlk açılışta güvenlik duvarına **Özel ağ** izni ver.
2. TV'de Gereçler → Xtream: sunucu `192.168.1.4` (pencerede yazan), kullanıcı `eyup`, şifre `1234`.
3. Filmleri `Videos\Filmler`'e koy. `linkler.ornek.txt` dosyasını `linkler.txt` adıyla kopyalayıp linklerini ekle (yeniden başlatma gerekmez).

## Telefondan link ekleme
Telefonun tarayıcısında sunucu adresini aç (ör. `http://192.168.1.4`), panel açılır.
Giriş bilgileri Xtream ile aynıdır. Buradan link eklenip silinebilir, tür otomatik algılanır
ya da elle seçilir. Panel `linkler.txt`'yi düzenler; dosyayı elle düzenlemek de hâlâ mümkün.

Not: Bağlantı şifrelenmemiş HTTP'dir ve yalnızca ev ağı içindir. `istekler.log`'da
`Authorization` başlığı maskelenir.

## linkler.txt
```
Görünecek ad | adres
Görünecek ad | adres | mod
```
Mod genelde otomatik belirlenir; gerekirse 3. alanla zorlanabilir:

| Mod | Ne zaman | Nasıl iletilir |
|---|---|---|
| `dogrudan` | `.mp4`, `.ts`, `.mkv`... | Olduğu gibi proxy; **ileri/geri sarma çalışır** |
| `akis` | `.m3u8` (HLS), `.mpd` (DASH) | ffmpeg ile MPEG-TS'e paketlenip canlı akıtılır |
| `sayfa` | Diğer her şey (web sayfası) | yt-dlp gerçek video adresini bulur, sonra `akis` gibi |

`akis` / `sayfa` ayrıntıları:
- Video H.264 ise **yeniden kodlanmaz** (CPU ~%1-3). Değilse (HEVC, VP9, AV1) H.264'e çevrilir; bu CPU yükü getirir.
- Ses AAC stereo değilse AAC stereo'ya çevrilir (hafif).
- 1080p üstü varyantlar seçilmez. Diske hiçbir şey yazılmaz; video indirilmeden, akarken oynar.
- Bu modda **ileri/geri sarma yoktur** (TV'ye uzunluğu bilinmeyen akış gider).
- DRM'li veya erişim korumalı kaynaklar aktarılmaz; log'a hata yazılır.

## TV uyumluluğu (Next, oynatıcı: NSPlayer/9.0), denenerek doğrulandı
- ✅ MP4 (H.264 + AAC), HTTP Range ile
- ✅ MPEG-TS (H.264 Main + AAC stereo), hem dosya hem uzunluğu bilinmeyen canlı akış
- ❔ DLNA: doğrulanmadı (Windows medya akışı listesinde TV görünmedi)
- TV, film adresini `direct_source` alanından değil, sunucu adresi + ID'den kendisi kurar; 10 haneli ID'lerde oynatmadı (7 haneye düşürüldü).

## Uç noktalar
- `/player_api.php`: giriş, VOD ve canlı kategoriler/listeler
- `/movie/<k>/<s>/<id>.<uzantı>`, `/live/<k>/<s>/<id>.<uzantı>`: oynatma
- `/get.php`: M3U listesi
- `/ekle`: link paneli (HTTP Basic Auth). `/` buraya yönlenir
- `/test-akis.ts`: TS uyumluluk testi (uzunluksuz akış)

## Sorun giderme
`istekler.log` her isteği, seçilen modu, ffmpeg özetini (`video h264 720p kopya, ses aac kopya` gibi) ve hataları içerir.
- `!!! kaynak: Kaynak okunamadi ... 403/404`: bağlantı ölü veya erişim yok
- `!!! kaynak: yt-dlp sayfayi cozemedi`: sayfa desteklenmiyor ya da video içermiyor
- TV bağlanamıyor: aynı ağ, Windows ağ profili **Özel**, güvenlik duvarı izni
- IP değişti: modemden bilgisayara sabit IP (DHCP rezervasyonu) ver
- Kaynağa bağlantı kurulamazsa sunucu 3 kez dener (`baglanti denemesi n/3` satırları). Yönlendirilen kaynaklarda (archive.org gibi) son adres 10 dk önbellekte tutulur, böylece her sarma tek bağlantıyla yapılır.
