# CadyBot

Kick kanalın için bir moderasyon botu. Kick'in **resmi API'sini** kullanır.

CadyBot, **CadyCommunity** çatısı altındaki ilk projedir (ileride Discord botu da gelecek). Tanıtım sitesi `site/` klasöründe; sitedeki Panel bağlantıları ve "Botu kanalına ekle" düğmeleri doğrudan `/panel/` adresine gider.

**Neler yapar?**
- **Yasaklı kelime filtresi:** Mesajı siler. Her kelime için ayrı ceza seçebilirsin: sadece silme, X dakika timeout ya da kalıcı ban.
- **Link filtresi:** Linkleri siler. Moderatörler ve yayıncı hiçbir filtreye takılmaz. Ceza vermek ve izinli siteler eklemek isteğe bağlıdır.
- **Moderatör komutları:** `!ban`, `!timeout`, `!unban`, `!kelimeekle`, `!kelimesil`, `!temizle`
- **Özel komutlar:** Pencereden kod yazmadan komut eklersin (ör. `!discord`).
- **Ayar penceresi:** Tüm seçenekleri buradan açıp kapatırsın. Değişiklikler hemen uygulanır.
- **İki çalışma modu:** Bilgisayarda pencereyle, sunucuda pencere olmadan.
- **Sorun bildir:** Pencereden tek tıkla GitHub'da sorun kaydı açarsın.

## Gereksinimler
- **Python 3.11 veya üstü.** Kurmak için: https://www.python.org/downloads/. Windows'ta kurulumda **"Add Python to PATH"** kutusunu işaretle.
- **Bot için ayrı bir Kick hesabı.** Bu hesapta 2FA (iki adımlı doğrulama) açık olmalı.
- Bot hesabı, yayıncı kanalında **moderatör** olmalı. Bunun için yayıncı hesabıyla Kick'in kanal ayarlarındaki moderatörler bölümünden bot hesabını ekle.

## 1. Kick geliştirici uygulamasını oluştur
1. **Bot hesabıyla** Kick'e giriş yap ve https://kick.com/settings/developer adresine git.
2. Yeni bir uygulama oluştur:
   - **Redirect URL:** `http://localhost:8000/callback` (sunucuda: `https://sunucu-adresin/callback`). Sunucu modunda yayıncı paneli için `https://sunucu-adresin/auth/callback` adresini de ekle.
   - **İzinler (scopes):** `user:read`, `channel:read`, `chat:write`, `events:subscribe`, `moderation:ban`, `moderation:chat_message:manage`
   - **Enable Webhooks:** Açık. **Webhook URL:** `https://dışarıdan-erişilen-adres/webhook` (aşağıdaki 4. adıma bak)
3. Sana verilen **Client ID** ve **Client Secret** bilgilerini bir sonraki adımda kullanacaksın.

## 2. Kurulum
Proje klasöründe bir terminal aç (Windows: klasörde boş bir yere Shift + sağ tık > "Terminalde aç"), sonra:

```bash
# 1) Sanal ortam oluştur: bu projeye özel, ayrı bir kütüphane kutusu
python -m venv .venv

# 2) Sanal ortamı etkinleştir
#    Windows:      .venv\Scripts\activate
#    Mac / Linux:  source .venv/bin/activate

# 3) Kütüphaneleri kur
pip install -r requirements.txt
```
Başarılı olursa satırın başında `(.venv)` görürsün.

Ardından `.env.example` dosyasını kopyala ve kopyanın adını `.env` yap. İçindeki değerleri kendi bilgilerinle doldur. **`.env` dosyasını kimseyle paylaşma.**

## 3. Çalıştırma
**Bilgisayarda (pencereyle):**
```bash
python -m src.main
```
İlk açılışta tarayıcıda Kick giriş sayfası açılır. Orada **bot hesabıyla** izin ver. Bot sonraki açılışlarda bu girişi hatırlar.

**Kolay yol:** `baslat.cmd` dosyasına çift tıkla. Önce ngrok tünelini (küçültülmüş ayrı pencerede) açar, adresini yazar, sonra botu başlatır. Bot kapanınca tüneli de kapatır. ngrok zaten açıksa ikincisini açmaz.

**Sunucuda (pencere olmadan):**
```bash
python -m src.main --headless
```
Sunucu modu **çok kanallıdır**: tek bot hesabı, yayıncıların panelden eklediği tüm kanallarda çalışır. Pencere modu ise tek kanallıdır (`.env`'deki `KICK_CHANNEL_SLUG`).

Sunucuda `.env` içinde şunlar olmalı:
- `KICK_REDIRECT_URI=https://sunucu-adresin/callback` (bot hesabı girişi)
- `STREAMER_REDIRECT_URI=https://sunucu-adresin/auth/callback` (yayıncıların panel girişi; boşsa bot adresinden türetilir)
- `KICK_CHANNEL_SLUG` boş bırakılabilir; kanallar panelden eklenir.
- `DATABASE_PATH`: veritabanı dosyası (ör. `/var/lib/cadybot/cadybot.db`).
- Bot bir ters vekilin (ör. Caddy) arkasındaysa `HOST=127.0.0.1` kalır, HTTPS'i vekil sağlar.

Kurulum sırası:
1. Tarayıcıda `https://sunucu-adresin/login` adresini açıp **bot hesabıyla** giriş yap (bir kez).
2. Yayıncılar web panelinden **Kick ile giriş** yapar, "Botu kanalıma ekle" der ve kendi chat'lerine `/mod CadyBot` yazar. Bot moderatör değilse Kick 403 döner, panel bunu uyarı olarak gösterir.
3. Her kanalın ayarları ayrıdır; yayıncı panelden veya chat komutlarıyla değiştirir, editör ekleyerek başkasına da yetki verebilir. Tüm değişiklikler kayıt altına alınır (audit log).

Sunucu **tek süreç** olarak çalışmalı (birden fazla worker yok): giriş bilgileri ve hız sınırları bellekte tutulur.

## 4. Webhook: Kick mesajları bota nasıl ulaşır?
Kick, chat mesajlarını internet üzerinden botun `/webhook` adresine gönderir. Bu yüzden botun internetten erişilebilir olması gerekiyor:
- **Sunucuda:** Sunucunun adresi zaten erişilebilir olur (HTTPS gerekir).
- **Bilgisayarda:** Bir **tünel** aracı gerekir. Tünel, internetten gelen istekleri senin bilgisayarına iletir (örnekler: Cloudflare Tunnel, ngrok). Tünelin verdiği adresin sonuna `/webhook` ekleyip Kick geliştirici ayarlarına yaz.

## Chat komutları (sadece moderatörler ve yayıncı)
| Komut | Ne yapar |
|---|---|
| `!ban kişi [sebep]` | Kalıcı ban |
| `!timeout kişi dakika [sebep]` | Süreli susturma (1-10080 dk) |
| `!unban kişi` | Ban veya timeout'u kaldırır |
| `!kelimeekle kelime sil\|ban\|timeout dakika` | Yasaklı listeye verilen cezayla ekler (timeout için dakika 1-10080). Kelime zaten varsa cezası güncellenir. Örnek: `!kelimeekle küfür timeout 10` |
| `!kelimesil kelime` | Kelimeyi yasaklı listeden çıkarır |
| `!temizle kişi` | Kişinin son 1 saatteki mesajlarını siler (bot açıkken gelenler) |

`!ban`, `!timeout` ve `!temizle` moderatörlere ve kanal sahibine uygulanmaz. Kick'in resmi API'si moderatör listesi vermediği için bot rolü chat rozetinden öğrenir: hedef son 24 saatte chat'te görülmediyse komut çalışmaz, bot "bu kişiyi görmedim" der; gerekirse Kick'in kendi `/ban` komutunu kullan. `!unban` herkese çalışır. Bot gördüğü rolleri veritabanında saklar (kullanıcı numarası, adı, mod mu, son görülme; mod olmayanlar 24 saat, modlar son görülmeden 90 gün sonra silinir), böylece yeniden başlayınca da bilir. Modluğu alınan kişi, bot onu tekrar rozetsiz görene kadar mod sayılır. Bilinen sınır: son 24 saatte rozetsiz yazıp sonra mod yapılan ve o zamandan beri yazmayan kişi korunmaz.

## Botu kullanan kanallar
CadyBot'u kullanıyorsan ve kanalının burada görünmesini istersen GitHub'da bir sorun kaydı (issue) açarak ya da bu listeye ekleme yapan bir değişiklik (pull request) göndererek kendini ekleyebilirsin.

| Kanal | Not |
|---|---|
| _(ilk sen ol!)_ | |

## Testler
```bash
python -m pytest
ruff check src tests
```

## Dosyalar
| Dosya | Görevi |
|---|---|
| `src/main.py` | Başlatıcı: pencere veya sunucu modunu seçer |
| `src/config.py` | `.env` dosyasını okur |
| `src/settings_store.py` | Ayarları doğrular ve veritabanına kaydeder |
| `src/auth.py` | Kick girişi (OAuth + PKCE) ve token yenileme |
| `src/kick_api.py` | Kick API istekleri (hata yakalama ve tekrar deneme içerir) |
| `src/webhook.py` | Web sunucusu: giriş ve webhook (imza doğrulamalı) |
| `src/bot.py` | Mesajları filtrelerden ve komutlardan geçirir |
| `src/moderation.py` | Kelime ve link filtreleri |
| `src/commands.py` | Chat komutları ve özel komutlar |
| `src/gui.py` | Ayar penceresi |
| `src/database.py` | SQLite veritabanı: kanallar, ayarlar, yetkiler, oturumlar, chat rolleri |
| `src/logging_setup.py` | Hata kayıt dosyası (`data/logs/cadybot.log`), gizli değerleri `***` yapar |
| `src/channel_registry.py` | Çok kanal: kanal başına ayar ve durum, gelen mesajı doğru kanala yönlendirir |
| `src/streamer_auth.py` | Yayıncıların panel girişi (Kick OAuth + PKCE) ve oturumlar |
| `src/api.py` | Panel API'si: kanallar, ayarlar, botu ekle/çıkar, editörler (CSRF ve hız sınırı) |
| `src/permissions.py` | Yetki kontrolü: kanal sahibi mi, editör mü |
| `tests/` | Otomatik testler |

## Bilinmesi gerekenler
- Bot sadece Kick'in resmi API'sini kullanır. Slow mode, emote-only, sadece takipçiler gibi modlar resmi API'de olmadığı için bu bot tarafından yapılamaz.
- `data/tokens.json` dosyası botun giriş anahtarını içerir. Bu dosyayı paylaşma.

## Lisans
Bu proje [MIT lisansı](LICENSE) ile paylaşılır.

## İletişim
- E-posta: [xirancat@gmail.com](mailto:xirancat@gmail.com)
- Hata ve öneriler için: [GitHub Issues](https://github.com/XiranCat/CadyBot/issues)
