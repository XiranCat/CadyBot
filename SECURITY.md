# Güvenlik

## Açık bildirme
CadyBot'ta bir güvenlik açığı bulursan lütfen herkese açık bir sorun kaydı (issue) **açma**.
Bunun yerine GitHub deposunun **Security > Report a vulnerability** bölümünden gizli olarak bildir.
Bildirimin en kısa sürede incelenir.

## Kendi botunu güvende tutmak için
- `.env` dosyasını ve `data` klasörünü (giriş token'ları) **kimseyle paylaşma**, GitHub'a yükleme.
- Client Secret'ın sızdığını düşünürsen kick.com/settings/developer sayfasından yenile.
- Bot hesabına sadece gerçekten gereken izinleri ver (README'deki 6 izin).
- Botun webhook adresini kullanan biri sahte mesaj gönderemez; bot her mesajın Kick imzasını doğrular.
