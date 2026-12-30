// ESP32 - ODA ÇALIŞMA KONFORU ÖLÇER  (v3: ham değer kaydı + sabit sınırlar)
// Sensörler: LD2410B radar + MQ135 + LDR + DHT11 + MAX4466
// Gerekli kütüphane: "DHT sensor library" (Adafruit) + "Adafruit Unified Sensor"
//
// Ses, ışık, hava ve kalabalık puanları HAM değerler üzerinden sabit sınırlarla hesaplanır.
// Bu sınırları paneldeki "Kalibrasyon" sekmesi kütüphane/yemekhane ölçümlerinden üretir;
// çıkan değerleri aşağıdaki KALİBRASYON bölümüne yapıştırın.
// Sınırlar değişse bile panel, kaydedilmiş ham verilerden puanları yeniden hesaplayabilir.

#include <DHT.h>
#include <WiFi.h>
#include <WiFiUdp.h>

// Wi-Fi adı ve şifreleri secrets.h dosyasında durur (repoya eklenmez).
#if __has_include("secrets.h")
  #include "secrets.h"
#else
  #error "secrets.h bulunamadi: secrets.example.h dosyasini secrets.h adiyla kopyalayip doldurun"
#endif

// =====================================================================
// WI-FI AYARLARI
// =====================================================================
// false: ESP32 mevcut bir ağa bağlanır (telefon hotspot'u / ev modemi)
// true : ESP32 kendi Wi-Fi ağını kurar, bilgisayar bu ağa bağlanır (modem gerekmez)
#define USE_ESP32_AP  false

const char* WIFI_SSID = SECRET_WIFI_SSID;   // bağlanılacak ağ (2.4 GHz olmalı)
const char* WIFI_PASS = SECRET_WIFI_PASS;

const char* AP_SSID = "OdaKonfor";       // ESP32'nin kuracağı ağ (USE_ESP32_AP true ise)
const char* AP_PASS = SECRET_AP_PASS;    // en az 8 karakter

const uint16_t UDP_PORT = 5005;          // panelin dinlediği port
WiFiUDP udp;
IPAddress bcastIP;
bool wifiReady = false;

// =====================================================================
// PINLER
// =====================================================================
#define RADAR_RX   17
#define RADAR_TX   16
#define RADAR_OUT   4
#define MQ135_PIN  34
#define LDR_PIN    35
#define MIC_PIN    32
#define DHT_PIN    27
#define DHT_TYPE   DHT11

// =====================================================================
// KALİBRASYON  (paneldeki "Kalibrasyon" sekmesinin verdiği değerleri buraya yapıştırın)
// =====================================================================
// Sıcaklık ve nem: standart konfor aralıkları (verilerden öğrenilmez)
float T_OK_LO = 20, T_OK_HI = 24, T_BAD_LO = 15, T_BAD_HI = 30;
float H_OK_LO = 40, H_OK_HI = 60, H_BAD_LO = 20, H_BAD_HI = 80;

// Aşağıdakilerin hepsinde BÜYÜK DEĞER = KÖTÜ.
// OK değerine kadar puan 100, BAD değerinde puan 0, arası doğrusal.
float NOISE_OK_RAW = 1500, NOISE_BAD_RAW = 2500;   // mikrofon tepeden tepeye (ham)  
float LDR_OK_RAW   = 2000, LDR_BAD_RAW   = 3700;  // LDR ham (bu bağlantıda büyük = karanlık)
float MQ_OK_RAW    = 600,  MQ_BAD_RAW    = 1200;  // MQ135 ham
float ACT_OK       = 30,   ACT_BAD       = 70;    // radar aktivite skoru

// Ekranda gösterilecek ışık yüzdesi için (puanı etkilemez)
const int LDR_DARK_RAW = 4000, LDR_BRIGHT_RAW = 200;

const unsigned long MQ_WARMUP_MS = 120000;        // MQ135 ısınma süresi (2 dk)

// Ağırlıklar
const float W_TEMP = 15, W_HUM = 5, W_AIR = 10, W_LIGHT = 35, W_NOISE = 30, W_CROWD = 5;

#define PRINT_MS    2000
#define DHT_MS      2000
#define WINDOW_MS  15000     // radar aktivite penceresi (30000 yaparsanız daha hızlı tepki verir)
#define STRONG_EN     40     // bu hareket enerjisinin altı "kıpırtı/nefes" sayılır, aktiviteye girmez
#define JUMP_CM       75     // bu kadar (1 kapı) mesafe değişimi = gerçek yer değiştirme
#define JUMP_MAX      15     // pencere başına bu kadar sıçrama = sıçrama puanı tavan

DHT dht(DHT_PIN, DHT_TYPE);

// =====================================================================
// RADAR
// =====================================================================
uint8_t rbuf[64]; int ridx = 0;
uint8_t  rState = 0, rMoveEn = 0, rStatEn = 0;
uint16_t rMoveDist = 0, rDetDist = 0;
bool radarOk = false;
unsigned long lastRadarFrame = 0;
uint32_t frames = 0, strongFrames = 0, energySum = 0, jumps = 0;
int lastDist = -1;
float activityScore = 0;
const char* activityLevel = "-";

// =====================================================================
// DİĞER SENSÖRLER (yumuşatılmış ham değerler)
// =====================================================================
float temp = NAN, hum = NAN;
float mqAvg = NAN, ldrAvg = NAN, noiseAvg = NAN;
int micMin = 4095, micMax = 0;
unsigned long tPrint = 0, tDht = 0, tWin = 0;

float ema(float prev, float x, float a) { return isnan(prev) ? x : prev + a * (x - prev); }

// [okLo, okHi] aralığında 100, badLo/badHi'ye doğru doğrusal düşüp 0 olur
float bandScore(float x, float okLo, float okHi, float badLo, float badHi) {
  if (x >= okLo && x <= okHi) return 100;
  if (x < okLo) return x <= badLo ? 0 : 100 * (x - badLo) / (okLo - badLo);
  return x >= badHi ? 0 : 100 * (badHi - x) / (badHi - okHi);
}

// Büyük değer = kötü: x <= ok -> 100, x >= bad -> 0
float worseScore(float x, float ok, float bad) {
  if (x <= ok) return 100;
  if (x >= bad) return 0;
  return 100 * (bad - x) / (bad - ok);
}

const char* durumAdi(uint8_t s) {
  switch (s) {
    case 0: return "Yok"; case 1: return "Hareketli";
    case 2: return "Sabit"; case 3: return "Har+Sabit";
    default: return "?";
  }
}

// ---------------- RADAR ----------------
void handleRadarFrame(uint8_t* f) {
  if (f[1] != 0xAA) return;
  rState    = f[2];
  rMoveDist = f[3] | (f[4] << 8);
  rMoveEn   = f[5];
  rStatEn   = f[8];
  rDetDist  = f[9] | (f[10] << 8);
  radarOk = true;
  lastRadarFrame = millis();

  frames++;
  bool moving = (rState == 1 || rState == 3);
  energySum += moving ? rMoveEn : 0;              // hareket yoksa enerji 0 sayılır
  if (moving && rMoveEn >= STRONG_EN) {           // sadece güçlü hareket
    strongFrames++;
    if (lastDist >= 0 && abs((int)rMoveDist - lastDist) > JUMP_CM) jumps++;
    lastDist = rMoveDist;
  }
}

void readRadar() {
  static const uint8_t H[4] = {0xF4, 0xF3, 0xF2, 0xF1};
  while (Serial2.available()) {
    uint8_t c = Serial2.read();
    rbuf[ridx++] = c;
    if (ridx <= 4) {
      if (c != H[ridx - 1]) ridx = (c == 0xF4) ? (rbuf[0] = c, 1) : 0;
      continue;
    }
    if (ridx >= 6) {
      uint16_t len = rbuf[4] | (rbuf[5] << 8);
      if (len > 40) { ridx = 0; continue; }
      if (ridx == 10 + len) {
        if (rbuf[ridx-4] == 0xF8 && rbuf[ridx-3] == 0xF7 &&
            rbuf[ridx-2] == 0xF6 && rbuf[ridx-1] == 0xF5)
          handleRadarFrame(&rbuf[6]);
        ridx = 0;
      }
    }
    if (ridx >= (int)sizeof(rbuf)) ridx = 0;
  }
}

void updateActivity() {
  if (!frames) return;
  float strongPct = 100.0 * strongFrames / frames;          // zamanın % kaçı güçlü hareket
  float avgEn     = (float)energySum / frames;               // ortalama hareket enerjisi (0-100)
  float jumpScore = 100.0 * min(jumps, (uint32_t)JUMP_MAX) / JUMP_MAX;
  activityScore = 0.4 * strongPct + 0.4 * avgEn + 0.2 * jumpScore;
  Serial.printf("[AKTIVITE] guclu hareket %%%.0f | ort. enerji %.0f | sicrama %u -> skor %.0f\n",
                strongPct, avgEn, jumps, activityScore);
  activityLevel = activityScore < 10 ? "BOS" :
                  activityScore < 30 ? "DUSUK" :
                  activityScore < 55 ? "ORTA" : "YOGUN";
  frames = strongFrames = energySum = jumps = 0;
}

// ---------------- WI-FI ----------------
void computeBroadcast(IPAddress ip, IPAddress mask) {
  for (int i = 0; i < 4; i++) bcastIP[i] = ip[i] | (~mask[i] & 0xFF);
}

void setupWiFi() {
  if (USE_ESP32_AP) {
    WiFi.mode(WIFI_AP);
    WiFi.softAP(AP_SSID, AP_PASS);
    computeBroadcast(WiFi.softAPIP(), IPAddress(255, 255, 255, 0));
    wifiReady = true;
    Serial.printf("\nESP32 agi kuruldu: \"%s\" (sifre: %s) | IP %s\n",
                  AP_SSID, AP_PASS, WiFi.softAPIP().toString().c_str());
  } else {
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    Serial.printf("\n\"%s\" agina baglaniliyor", WIFI_SSID);
    unsigned long t = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t < 15000) { delay(500); Serial.print("."); }
    if (WiFi.status() == WL_CONNECTED) {
      computeBroadcast(WiFi.localIP(), WiFi.subnetMask());
      wifiReady = true;
      Serial.printf("\nBaglandi! ESP32 IP: %s | yayin: %s\n",
                    WiFi.localIP().toString().c_str(), bcastIP.toString().c_str());
    } else {
      Serial.println("\nWi-Fi baglanamadi! (ag adi/sifre, 2.4 GHz?) USB ile calismaya devam ediliyor.");
    }
  }
  Serial.printf("Veri UDP %u portuna gonderilecek.\n", UDP_PORT);
}

void sendData(const char* line) {
  Serial.print(line);
  if (!USE_ESP32_AP) {
    bool ok = WiFi.status() == WL_CONNECTED;
    if (ok && !wifiReady) {
      computeBroadcast(WiFi.localIP(), WiFi.subnetMask());
      Serial.printf("Wi-Fi baglandi: %s\n", WiFi.localIP().toString().c_str());
    }
    wifiReady = ok;
  }
  if (!wifiReady) return;
  udp.beginPacket(bcastIP, UDP_PORT);
  udp.print(line);
  udp.endPacket();
}

// ---------------- SETUP ----------------
void setup() {
  Serial.begin(115200);
  Serial2.setRxBufferSize(1024);
  Serial2.begin(256000, SERIAL_8N1, RADAR_RX, RADAR_TX);
  pinMode(RADAR_OUT, INPUT_PULLDOWN);
  analogReadResolution(12);
  analogSetAttenuation(ADC_11db);
  dht.begin();
  setupWiFi();
  delay(1000);
  Serial.println("\n=== ODA CALISMA KONFORU OLCER v3 ===");
  Serial.println("MQ135 2 dk isinacak. Olcum boyunca ESP32'yi kapatmayin (powerbank).");
  tPrint = tDht = tWin = millis();
}

// ---------------- LOOP ----------------
void loop() {
  readRadar();

  int m = analogRead(MIC_PIN);
  if (m < micMin) micMin = m;
  if (m > micMax) micMax = m;

  unsigned long now = millis();

  if (now - tDht >= DHT_MS) {
    tDht = now;
    float t = dht.readTemperature(), h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) { temp = t; hum = h; }
  }

  if (now - tWin >= WINDOW_MS) { tWin = now; updateActivity(); }

  if (now - tPrint < PRINT_MS) return;
  tPrint = now;

  // ---- Ham ölçümler (yumuşatılmış) ----
  noiseAvg = ema(noiseAvg, micMax - micMin, 0.3);
  micMin = 4095; micMax = 0;
  mqAvg  = ema(mqAvg,  analogRead(MQ135_PIN), 0.2);
  ldrAvg = ema(ldrAvg, analogRead(LDR_PIN),   0.3);

  bool mqReady = now > MQ_WARMUP_MS;
  float lightPct = constrain(map((int)ldrAvg, LDR_DARK_RAW, LDR_BRIGHT_RAW, 0, 100), 0, 100);
  float airRatio = mqAvg / MQ_OK_RAW;     // "iyi" sınıra göre oran (bilgi amaçlı)

  if (now - lastRadarFrame > 2000) radarOk = false;
  bool occupied = radarOk && (rState != 0 || digitalRead(RADAR_OUT));

  // ---- Alt puanlar ----
  float sTemp  = isnan(temp) ? -1 : bandScore(temp, T_OK_LO, T_OK_HI, T_BAD_LO, T_BAD_HI);
  float sHum   = isnan(hum)  ? -1 : bandScore(hum,  H_OK_LO, H_OK_HI, H_BAD_LO, H_BAD_HI);
  float sAir   = mqReady ? worseScore(mqAvg, MQ_OK_RAW, MQ_BAD_RAW) : -1;
  float sLight = worseScore(ldrAvg, LDR_OK_RAW, LDR_BAD_RAW);
  float sNoise = worseScore(noiseAvg, NOISE_OK_RAW, NOISE_BAD_RAW);
  float sCrowd = radarOk ? worseScore(activityScore, ACT_OK, ACT_BAD) : -1;

  const char* names[6] = {"Sicaklik", "Nem", "Hava kalitesi", "Isik", "Gurultu", "Kalabalik"};
  const char* tips[6]  = {
    "Isitma/sogutmayi ayarlayin", "Nemlendirici/nem alici veya havalandirma",
    "Pencere acip havalandirin", "Aydinlatmayi artirin / masa lambasi",
    "Sessiz bir ortam saglayin / kulaklik", "Oda kalabalik, daha sakin bir oda tercih edin"
  };
  float s[6] = {sTemp, sHum, sAir, sLight, sNoise, sCrowd};
  float w[6] = {W_TEMP, W_HUM, W_AIR, W_LIGHT, W_NOISE, W_CROWD};

  float sum = 0, wsum = 0; int worst = -1;
  for (int i = 0; i < 6; i++) {
    if (s[i] < 0) continue;
    sum += s[i] * w[i]; wsum += w[i];
    if (worst < 0 || s[i] < s[worst]) worst = i;
  }
  float comfort = wsum > 0 ? sum / wsum : 0;
  const char* label = comfort >= 85 ? "COK IYI" : comfort >= 70 ? "IYI" :
                      comfort >= 50 ? "ORTA" : comfort >= 30 ? "KOTU" : "COK KOTU";

  // ---- Okunur rapor ----
  Serial.println("==============================================");
  Serial.printf("KONFOR PUANI: %3.0f / 100  -> %s   %s\n",
                comfort, label, occupied ? "(odada kisi var)" : "(oda bos)");
  if (worst >= 0 && s[worst] < 70)
    Serial.printf("En buyuk sorun: %s (%.0f puan) -> %s\n", names[worst], s[worst], tips[worst]);
  Serial.println("----------------------------------------------");
  if (sTemp < 0) Serial.println("Sicaklik : okunamadi");
  else Serial.printf("Sicaklik : %5.1f C          puan %3.0f\n", temp, sTemp);
  if (sHum < 0)  Serial.println("Nem      : okunamadi");
  else Serial.printf("Nem      : %5.0f %%          puan %3.0f\n", hum, sHum);
  if (!mqReady) Serial.printf("Hava     : isiniyor (%lu sn kaldi)  ham %.0f\n",
                              (MQ_WARMUP_MS - now) / 1000, mqAvg);
  else Serial.printf("Hava     : ham %4.0f          puan %3.0f\n", mqAvg, sAir);
  Serial.printf("Isik     : ham %4.0f (~%%%.0f)  puan %3.0f\n", ldrAvg, lightPct, sLight);
  Serial.printf("Gurultu  : ham %4.0f          puan %3.0f\n", noiseAvg, sNoise);
  if (radarOk)
    Serial.printf("Radar    : %-9s %4u cm | aktivite %s (skor %.0f)  puan %3.0f\n",
                  durumAdi(rState), rDetDist, activityLevel, activityScore, sCrowd);
  else
    Serial.println("Radar    : veri yok!");

  // ---- Panel için makine okunur satır ----
  // sicaklik,nem,mq135,hava_orani,isik,gurultu,doluluk,mesafe,aktivite,konfor,
  // p_sicaklik,p_nem,p_hava,p_isik,p_gurultu,p_kalabalik,ldr_ham   (-1 = yok)
  char line[220];
  snprintf(line, sizeof(line),
           "@DATA,%.1f,%.0f,%.0f,%.2f,%.0f,%.0f,%d,%u,%.0f,%.1f,%.0f,%.0f,%.0f,%.0f,%.0f,%.0f,%.0f\n",
           temp, hum, mqAvg, mqReady ? airRatio : -1.0f, lightPct, noiseAvg,
           occupied ? 1 : 0, rDetDist, activityScore, comfort,
           sTemp, sHum, sAir, sLight, sNoise, sCrowd, ldrAvg);
  sendData(line);
}