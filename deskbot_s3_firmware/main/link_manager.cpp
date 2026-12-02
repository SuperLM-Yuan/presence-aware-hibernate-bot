#include "link_manager.hpp"
#include "provision_portal.hpp"
#include <stdio.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/idf_additions.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_mac.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_heap_caps.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "cJSON.h"
#include "lwip/sockets.h"
#include "driver/usb_serial_jtag.h"

#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

static const char *TAG = "LINK_MGR";
static const char *FW_VER = "1.0.2";
static constexpr int UDP_PORT = 19527;
static LinkManager *g_link = nullptr;
static esp_netif_t *s_ap_netif = nullptr;
static uint16_t g_nus_tx_val_handle = 0;
static uint8_t g_ble_addr_type = 0;

// Nordic UART Service UUIDs (reversed byte order for NimBLE BLE_UUID128_INIT)
static const ble_uuid128_t UUID_NUS_SVC = BLE_UUID128_INIT(
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0,
    0x93, 0xf3, 0xa3, 0xb5, 0x01, 0x00, 0x40, 0x6e);
static const ble_uuid128_t UUID_NUS_RX = BLE_UUID128_INIT(
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0,
    0x93, 0xf3, 0xa3, 0xb5, 0x02, 0x00, 0x40, 0x6e);
static const ble_uuid128_t UUID_NUS_TX = BLE_UUID128_INIT(
    0x9e, 0xca, 0xdc, 0x24, 0x0e, 0xe5, 0xa9, 0xe0,
    0x93, 0xf3, 0xa3, 0xb5, 0x03, 0x00, 0x40, 0x6e);

static void ble_start_advertising();
static void on_portal_wifi(const char *ssid, const char *pass) {
    if (g_link) g_link->apply_wifi_credentials(ssid, pass);
}

// BLE 写入可能被 MTU 切成多段：按行重组后再解析，防止长 JSON (如 Wi-Fi 配网) 被截断
static char g_ble_line[384];
static int g_ble_line_len = 0;

static int nus_rx_access_cb(uint16_t conn_handle, uint16_t attr_handle,
                            struct ble_gatt_access_ctxt *ctxt, void *arg) {
    if (ctxt->op == BLE_GATT_ACCESS_OP_WRITE_CHR && g_link) {
        char buf[256];
        uint16_t len = OS_MBUF_PKTLEN(ctxt->om);
        if (len >= sizeof(buf)) len = sizeof(buf) - 1;
        ble_hs_mbuf_to_flat(ctxt->om, buf, len, nullptr);
        for (uint16_t i = 0; i < len; ++i) {
            char c = buf[i];
            if (c == '\n' || c == '\r') {
                if (g_ble_line_len > 0) {
                    g_ble_line[g_ble_line_len] = '\0';
                    g_link->handle_rx_line(g_ble_line);
                    g_ble_line_len = 0;
                }
            } else if (g_ble_line_len < (int)sizeof(g_ble_line) - 1) {
                g_ble_line[g_ble_line_len++] = c;
            } else {
                g_ble_line_len = 0; // 溢出丢弃
            }
        }
    }
    return 0;
}

static int nus_tx_access_cb(uint16_t conn_handle, uint16_t attr_handle,
                            struct ble_gatt_access_ctxt *ctxt, void *arg) {
    return 0;
}

static const struct ble_gatt_chr_def g_nus_chrs[] = {
    {
        .uuid = &UUID_NUS_RX.u,
        .access_cb = nus_rx_access_cb,
        .arg = nullptr,
        .descriptors = nullptr,
        .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP,
        .min_key_size = 0,
        .val_handle = nullptr,
        .cpfd = nullptr,
    },
    {
        .uuid = &UUID_NUS_TX.u,
        .access_cb = nus_tx_access_cb,
        .arg = nullptr,
        .descriptors = nullptr,
        .flags = BLE_GATT_CHR_F_NOTIFY | BLE_GATT_CHR_F_READ,
        .min_key_size = 0,
        .val_handle = &g_nus_tx_val_handle,
        .cpfd = nullptr,
    },
    {0}
};

static const struct ble_gatt_svc_def g_gatt_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &UUID_NUS_SVC.u,
        .includes = nullptr,
        .characteristics = g_nus_chrs,
    },
    {0}
};

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg) {
    switch (event->type) {
        case BLE_GAP_EVENT_CONNECT:
            if (event->connect.status == 0) {
                if (g_link) g_link->set_ble_connected(true, event->connect.conn_handle);
            } else {
                ble_start_advertising();
            }
            break;
        case BLE_GAP_EVENT_DISCONNECT:
            if (g_link) g_link->set_ble_connected(false, 0);
            ble_start_advertising();
            break;
        case BLE_GAP_EVENT_ADV_COMPLETE:
            ble_start_advertising();
            break;
        default:
            break;
    }
    return 0;
}

static const char *ble_current_name() {
    if (!g_link) return "DeskBot-S3";
    if (g_link->setup_ap_active() || g_link->wifi_ssid()[0] == '\0') return g_link->setup_ble_name();
    return g_link->device_name();
}

static void refresh_ble_adv() {
    ble_svc_gap_device_name_set(ble_current_name());
    ble_gap_adv_stop();
    ble_start_advertising();
}

static void ble_start_advertising() {
    struct ble_hs_adv_fields fields = {};
    fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    const char *name = ble_current_name();
    fields.name = (uint8_t *)name;
    fields.name_len = strlen(name);
    fields.name_is_complete = 1;
    ble_gap_adv_set_fields(&fields);

    struct ble_gap_adv_params adv = {};
    adv.conn_mode = BLE_GAP_CONN_MODE_UND;
    adv.disc_mode = BLE_GAP_DISC_MODE_GEN;
    ble_gap_adv_start(g_ble_addr_type, nullptr, BLE_HS_FOREVER, &adv, ble_gap_event_cb, nullptr);
}

static void ble_on_sync() {
    ble_hs_util_ensure_addr(0);
    ble_hs_id_infer_auto(0, &g_ble_addr_type);
    ble_start_advertising();
}

static void nimble_host_task(void *param) {
    nimble_port_run();
    nimble_port_freertos_deinit();
}

// 跨任务共享（BLE 回调写、wifi_mgr 任务读）：必须 volatile，否则 -O2 下任务永远读到旧值
static volatile bool g_has_wifi_ssid = false;

static int64_t now_ms() { return esp_timer_get_time() / 1000; }

// 用 ESP-IDF 标准方式直连（由 SDK 内部完成扫描），不主动 esp_wifi_scan_start：
// 主动扫描会占用内部 DMA/PSRAM 并阻塞主循环，在这块 LCD+摄像头板上会导致花屏和 0x3001 状态忙。
// 返回 true = 已成功发起连接
static bool wifi_connect_direct(LinkManager *mgr) {
    const char *ssid = mgr->wifi_ssid();
    const char *pass = mgr->wifi_pass();

    wifi_config_t wcfg = {};
    snprintf((char *)wcfg.sta.ssid, sizeof(wcfg.sta.ssid), "%.31s", ssid);
    snprintf((char *)wcfg.sta.password, sizeof(wcfg.sta.password), "%.63s", pass);
    wcfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    wcfg.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    wcfg.sta.threshold.authmode = WIFI_AUTH_OPEN;
    wcfg.sta.pmf_cfg.capable = true;
    wcfg.sta.pmf_cfg.required = false;
    esp_err_t e1 = esp_wifi_set_config(WIFI_IF_STA, &wcfg);
    if (e1 == ESP_ERR_WIFI_STATE) {
        // 状态机忙：先断开让出，下轮再试（不在事件回调里阻塞）
        esp_wifi_disconnect();
        mgr->set_wifi_diag("set_config状态忙(3001)，已断开待重试");
        return false;
    }
    esp_err_t e2 = esp_wifi_connect();
    char d[96];
    snprintf(d, sizeof(d), "发起连接 '%s' set=%x conn=%x", ssid, e1, e2);
    mgr->set_wifi_diag(d);
    return (e1 == ESP_OK && e2 == ESP_OK);
}

// 连接管理由 app_main 主循环通过 wifi_poll() 驱动，不再依赖独立任务（避免任务创建失败/被饿死导致永不扫描）

// ---------------- Wi-Fi Event Handler ----------------
static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data) {
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (g_has_wifi_ssid && g_link) {
            g_link->set_wifi_state(1, 0);
            g_link->set_wifi_diag("Wi-Fi 已启动，等待主循环扫描");
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        auto *dis = (wifi_event_sta_disconnected_t *)data;
        int reason = dis ? (int)dis->reason : 0;
        if (g_link) g_link->on_wifi_disconnected(reason);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        auto *ev = (ip_event_got_ip_t *)data;
        char ip[24];
        snprintf(ip, sizeof(ip), IPSTR, IP2STR(&ev->ip_info.ip));
        if (g_link) g_link->on_wifi_got_ip(ip);
    }
}

// ---------------- USB RX Task ----------------
static void usb_rx_task(void *arg) {
    auto *mgr = (LinkManager *)arg;
    char line[256];
    int idx = 0;
    uint8_t ch;
    while (true) {
        int n = usb_serial_jtag_read_bytes(&ch, 1, pdMS_TO_TICKS(50));
        if (n > 0) {
            if (ch == '\n' || ch == '\r') {
                if (idx > 0) {
                    line[idx] = '\0';
                    mgr->handle_rx_line(line);
                    idx = 0;
                }
            } else if (idx < (int)sizeof(line) - 1) {
                line[idx++] = (char)ch;
            }
        }
    }
}

// ---------------- UDP RX Task ----------------
static void udp_rx_task(void *arg) {
    struct UdpCtx { LinkManager *mgr; int *sock; uint32_t *pc_ip; };
    auto *ctx = (UdpCtx *)arg;
    char buf[384];
    while (true) {
        if (*(ctx->sock) < 0) {
            vTaskDelay(pdMS_TO_TICKS(500));
            continue;
        }
        struct sockaddr_in src = {};
        socklen_t slen = sizeof(src);
        int len = recvfrom(*(ctx->sock), buf, sizeof(buf) - 1, 0, (struct sockaddr *)&src, &slen);
        if (len > 0) {
            buf[len] = '\0';
            char *saveptr = nullptr;
            char *line = strtok_r(buf, "\r\n", &saveptr);
            while (line) {
                ctx->mgr->handle_rx_line(line, src.sin_addr.s_addr);
                line = strtok_r(nullptr, "\r\n", &saveptr);
            }
        }
    }
}

// ---------------- LinkManager Impl ----------------
void LinkManager::init(bool usb_mode,
                       CmdModeCallback on_mode,
                       CmdWifiCallback on_wifi,
                       TelemetryCallback on_telemetry,
                       StageCallback on_stage,
                       CmdCalibBgCallback on_calib_bg) {
    g_link = this;
    usb_mode_ = usb_mode;
    on_mode_ = on_mode;
    on_wifi_ = on_wifi;
    on_telemetry_ = on_telemetry;
    on_calib_bg_ = on_calib_bg;
    load_identity_and_wifi();

    if (usb_mode_) {
        start_usb_link();
    } else {
        // 恢复 BLE 优先（BLE host 必须先起来，否则 PC 连不上、看不到诊断）；
        // Wi-Fi 的 NO_MEM 通过 sdkconfig 降低内存占用解决，而非调顺序。
        if (on_stage) on_stage("1A: BLE INIT...");
        start_ble_link();
        if (on_stage) on_stage("1A: BLE OK!");
        vTaskDelay(pdMS_TO_TICKS(150));
        if (on_stage) on_stage("1B: WIFI INIT...");
        start_wifi_link();
        if (on_stage) on_stage("1B: WIFI OK!");
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

void LinkManager::start_usb_link() {
    usb_serial_jtag_driver_config_t cfg = USB_SERIAL_JTAG_DRIVER_CONFIG_DEFAULT();
    cfg.rx_buffer_size = 1024;
    cfg.tx_buffer_size = 1024;
    usb_serial_jtag_driver_install(&cfg);
    xTaskCreate(usb_rx_task, "usb_rx", 4096, this, 4, nullptr);
}

void LinkManager::start_ble_link() {
    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nimble_port_init failed: 0x%x", err);
        return;
    }
    ble_svc_gap_init();
    ble_svc_gatt_init();
    ble_svc_gap_device_name_set(ble_current_name());
    ble_gatts_count_cfg(g_gatt_svcs);
    ble_gatts_add_svcs(g_gatt_svcs);
    ble_hs_cfg.sync_cb = ble_on_sync;
    nimble_port_freertos_init(nimble_host_task);
    mem_snap('b');   // BLE 起来后内部 RAM 用量
}

void LinkManager::start_wifi_link() {
    set_wifi_diag("初始化: netif...");
    esp_err_t ne = esp_netif_init();
    if (ne != ESP_OK && ne != ESP_ERR_INVALID_STATE) {
        char d[96]; snprintf(d, sizeof(d), "FAIL:esp_netif_init=0x%x", ne); set_wifi_diag(d); return;
    }
    esp_err_t ev_err = esp_event_loop_create_default();
    if (ev_err != ESP_OK && ev_err != ESP_ERR_INVALID_STATE) {
        char d[96]; snprintf(d, sizeof(d), "FAIL:event_loop=0x%x", ev_err); set_wifi_diag(d); return;
    }
    esp_netif_create_default_wifi_sta();

    set_wifi_diag("初始化: esp_wifi_init...");
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    // 运行期强制最小缓冲：不依赖 sdkconfig（kconfgen 会把超出 range 的值静默丢弃改回默认，
    // 之前写 STATIC_RX=0 就属于非法值，被悄悄改回 16 —— 每帧 16×1.6KB=25.6KB 内部连续块，
    // 7KB 最大连续块永远申请不到 → ESP_ERR_NO_MEM。这里直接覆盖，绕开配置文件的坑。
    cfg.static_rx_buf_num  = 4;   // 合法范围 2..25
    cfg.dynamic_rx_buf_num = 8;   // 走 PSRAM
    cfg.static_tx_buf_num  = 2;   // 合法范围 1..64
    cfg.cache_tx_buf_num   = 2;
    cfg.rx_ba_win          = 2;   // 合法范围 2..32
    cfg.mgmt_sbuf_num      = 6;   // 合法范围 6..32
    cfg.rx_mgmt_buf_num    = 3;   // 合法范围 1..10
    esp_err_t err = esp_wifi_init(&cfg);
    if (err != ESP_OK) {
        char d[128];
        snprintf(d, sizeof(d), "FAIL:wifi=0x%x iT=%u iF=%u iB=%u pF=%u S[%s]", err,
                 (unsigned)(heap_caps_get_total_size(MALLOC_CAP_INTERNAL) / 1024),
                 (unsigned)(heap_caps_get_free_size(MALLOC_CAP_INTERNAL) / 1024),
                 (unsigned)(heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT) / 1024),
                 (unsigned)(heap_caps_get_free_size(MALLOC_CAP_SPIRAM) / 1024),
                 mem_snap_);
        set_wifi_diag(d);
        ESP_LOGE(TAG, "esp_wifi_init failed: 0x%x", err);
        return;
    }
    esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, nullptr);
    esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, nullptr);

    // 中国国家码：允许 1-13 信道（默认 world-safe 可能漏掉 12/13 信道的手机热点）
    wifi_country_t country = {};
    snprintf(country.cc, sizeof(country.cc), "CN");
    country.schan = 1;
    country.nchan = 13;
    country.policy = WIFI_COUNTRY_POLICY_AUTO;
    esp_wifi_set_country(&country);

    // Read saved Wi-Fi SSID/PASS from NVS
    nvs_handle_t h;
    if (nvs_open("deskbot", NVS_READONLY, &h) == ESP_OK) {
        size_t sl = sizeof(wifi_ssid_), pl = sizeof(wifi_pass_);
        nvs_get_str(h, "ssid", wifi_ssid_, &sl);
        nvs_get_str(h, "pass", wifi_pass_, &pl);
        nvs_close(h);
    }

    g_has_wifi_ssid = (wifi_ssid_[0] != '\0');
    if (g_has_wifi_ssid) wifi_state_ = 1;

    if (!s_ap_netif) s_ap_netif = esp_netif_create_default_wifi_ap();
    ap_netif_ready_ = (s_ap_netif != nullptr);

    // 已经有保存的网络时先只做 STA。连不上再打开配网热点，并且打开后先停掉 STA，
    // 否则扫信道会把热点的网页通道占掉，手机连上了也打不开页面。
    if (!g_has_wifi_ssid) {
        if (!configure_setup_ap()) esp_wifi_set_mode(WIFI_MODE_STA);
    } else {
        esp_wifi_set_mode(WIFI_MODE_STA);
    }

    set_wifi_diag("初始化: esp_wifi_start...");
    err = esp_wifi_start();
    if (err != ESP_OK) {
        char d[96]; snprintf(d, sizeof(d), "FAIL:esp_wifi_start=0x%x", err); set_wifi_diag(d);
        ESP_LOGE(TAG, "esp_wifi_start failed: 0x%x", err);
        return;
    }
    if (setup_ap_) {
        portal_start(on_portal_wifi);
        char d[120];
        snprintf(d, sizeof(d), "配网热点 %s 已打开，浏览器打开 192.168.4.1", device_name_);
        set_wifi_diag(d);
        refresh_ble_adv();
    } else {
        set_wifi_diag("Wi-Fi已启动(未配SSID)");
        // 成功时把分阶段内存快照写进诊断，方便判断后面摄像头/人脸检测还剩多少内部 RAM
        char d[128];
        snprintf(d, sizeof(d), "Wi-Fi已启动 iF=%u/%u S[%s]",
                 (unsigned)(heap_caps_get_free_size(MALLOC_CAP_INTERNAL) / 1024),
                 (unsigned)(heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT) / 1024),
                 mem_snap_);
        set_wifi_diag(d);
    }
    // 适度限制发射功率 (12dBm)，防止桌面小电源/细USB线瞬时拉低电压触发欠压复位
    esp_wifi_set_max_tx_power(48);

    // 连接管理改由 app_main 主循环调用 wifi_poll() 驱动，不建独立任务

    // Create UDP socket for broadcast/unicast
    udp_sock_ = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (udp_sock_ >= 0) {
        int bcast = 1;
        setsockopt(udp_sock_, SOL_SOCKET, SO_BROADCAST, &bcast, sizeof(bcast));
        struct sockaddr_in bind_addr = {};
        bind_addr.sin_family = AF_INET;
        bind_addr.sin_port = htons(UDP_PORT);
        bind_addr.sin_addr.s_addr = htonl(INADDR_ANY);
        bind(udp_sock_, (struct sockaddr *)&bind_addr, sizeof(bind_addr));

        struct UdpCtx { LinkManager *mgr; int *sock; uint32_t *pc_ip; };
        auto *ctx = new UdpCtx{this, &udp_sock_, &pc_ip_be_};
        if (xTaskCreatePinnedToCoreWithCaps(udp_rx_task, "udp_rx", 4096, ctx, 4, nullptr, 0,
                                            MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT) != pdPASS) {
            xTaskCreate(udp_rx_task, "udp_rx", 3584, ctx, 4, nullptr);
        }
    }
}

static portMUX_TYPE g_wifi_mux = portMUX_INITIALIZER_UNLOCKED;

void LinkManager::apply_wifi_credentials(const char *ssid, const char *pass) {
    // 只写内存待办队列，绝不在 BLE / PSRAM-stack HTTP 任务里直接写 NVS Flash！
    portENTER_CRITICAL(&g_wifi_mux);
    snprintf(pending_ssid_, sizeof(pending_ssid_), "%s", ssid ? ssid : "");
    snprintf(pending_pass_, sizeof(pending_pass_), "%s", pass ? pass : "");
    pending_wifi_flag_ = true;
    portEXIT_CRITICAL(&g_wifi_mux);
    set_wifi_diag("已收到配网请求，正在连接...");
}

void LinkManager::commit_pending_wifi() {
    if (!pending_wifi_flag_) return;
    char ssid[33];
    char pass[65];
    portENTER_CRITICAL(&g_wifi_mux);
    snprintf(ssid, sizeof(ssid), "%s", pending_ssid_);
    snprintf(pass, sizeof(pass), "%s", pending_pass_);
    pending_wifi_flag_ = false;
    portEXIT_CRITICAL(&g_wifi_mux);

    nvs_handle_t h;
    if (nvs_open("deskbot", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_str(h, "ssid", ssid);
        nvs_set_str(h, "pass", pass);
        nvs_commit(h);
        nvs_close(h);
    }
    snprintf(wifi_ssid_, sizeof(wifi_ssid_), "%s", ssid);
    snprintf(wifi_pass_, sizeof(wifi_pass_), "%s", pass);

    if (!usb_mode_) {
        g_has_wifi_ssid = (wifi_ssid_[0] != '\0');
        wifi_reason_ = 0;
        wifi_state_ = g_has_wifi_ssid ? 1 : 0;
        wifi_trying_ = false;
        wifi_busy_fail_cnt_ = 0;
        sta_fail_streak_ = 0;
        portal_holding_sta_ = false;
        if (setup_ap_) {
            quiet_disconnect_ = false;
            esp_wifi_set_mode(WIFI_MODE_APSTA);
            vTaskDelay(pdMS_TO_TICKS(150));
            wifi_next_try_ms_ = now_ms() + 400;
        } else if (wifi_connected_) {
            quiet_disconnect_ = true;
            esp_wifi_disconnect();
            wifi_next_try_ms_ = now_ms() + 1200;
        } else {
            quiet_disconnect_ = false;
            esp_wifi_disconnect();
            wifi_next_try_ms_ = now_ms() + 600;
        }
        set_wifi_diag("正在连接你填写的网络");
        ESP_LOGI(TAG, "commit wifi '%s': mode=%s will connect soon",
                 wifi_ssid_, setup_ap_ ? "AP->APSTA" : "STA");
    }
}

void LinkManager::cache_nearby_ssids() {
    // 仅在切纯 AP 之前、STA 仍处于开启状态时快速扫描一次，供手机配网页秒开展示
    wifi_scan_config_t cfg = {};
    cfg.scan_type = WIFI_SCAN_TYPE_ACTIVE;
    cfg.scan_time.active.min = 50;
    cfg.scan_time.active.max = 100;
    if (esp_wifi_scan_start(&cfg, true) != ESP_OK) return;
    wifi_ap_record_t *rec = (wifi_ap_record_t *)heap_caps_malloc(12 * sizeof(wifi_ap_record_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!rec) { esp_wifi_clear_ap_list(); return; }
    uint16_t n = 12;
    char *buf = (char *)heap_caps_malloc(768, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (buf && esp_wifi_scan_get_ap_records(&n, rec) == ESP_OK) {
        int used = snprintf(buf, 768, "[");
        int added = 0;
        for (int i = 0; i < (int)n && added < 8 && used < 720; ++i) {
            if (rec[i].ssid[0] == '\0') continue;
            if (strncmp((const char *)rec[i].ssid, "DeskBot-S3", 10) == 0) continue;
            bool dup = false;
            for (int k = 0; k < i; ++k) {
                if (strcmp((const char *)rec[k].ssid, (const char *)rec[i].ssid) == 0) { dup = true; break; }
            }
            if (dup) continue;
            char clean[33];
            int j = 0;
            for (int c = 0; rec[i].ssid[c] && j < 32; ++c) {
                unsigned char ch = rec[i].ssid[c];
                if (ch < 0x20 || ch == '"' || ch == '\\') continue;
                clean[j++] = (char)ch;
            }
            clean[j] = '\0';
            if (!clean[0]) continue;
            int wr = snprintf(buf + used, 768 - used, "%s{\"s\":\"%s\",\"r\":%d}",
                              added ? "," : "", clean, (int)rec[i].rssi);
            if (wr < 0 || used + wr >= 760) break;
            used += wr;
            added++;
        }
        snprintf(buf + used, 768 - used, "]");
        portal_set_scan_cache(buf);
    }
    esp_wifi_clear_ap_list();
    if (buf) free(buf);
    free(rec);
}

void LinkManager::load_identity_and_wifi() {
    uint8_t mac[6] = {};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    snprintf(device_id_, sizeof(device_id_), "%02X%02X%02X%02X%02X%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    snprintf(device_name_, sizeof(device_name_), "DeskBot-S3-%02X%02X", mac[4], mac[5]);
    snprintf(setup_ble_name_, sizeof(setup_ble_name_), "DeskBot-S3-Setup-%02X%02X", mac[4], mac[5]);

    nvs_handle_t h;
    if (nvs_open("deskbot", NVS_READONLY, &h) == ESP_OK) {
        size_t sl = sizeof(wifi_ssid_), pl = sizeof(wifi_pass_);
        nvs_get_str(h, "ssid", wifi_ssid_, &sl);
        nvs_get_str(h, "pass", wifi_pass_, &pl);
        nvs_close(h);
    }
    g_has_wifi_ssid = (wifi_ssid_[0] != '\0');
    if (g_has_wifi_ssid) wifi_state_ = 1;
}

bool LinkManager::configure_setup_ap() {
    if (setup_ap_) return true;
    if (!s_ap_netif) {
        s_ap_netif = esp_netif_create_default_wifi_ap();
        ap_netif_ready_ = (s_ap_netif != nullptr);
    }
    esp_err_t mode_err = esp_wifi_set_mode(WIFI_MODE_AP);
    wifi_config_t apcfg = {};
    snprintf((char *)apcfg.ap.ssid, sizeof(apcfg.ap.ssid), "%s", device_name_);
    apcfg.ap.ssid_len = strlen((char *)apcfg.ap.ssid);
    apcfg.ap.channel = 6;
    apcfg.ap.authmode = WIFI_AUTH_OPEN;
    apcfg.ap.max_connection = 2;
    apcfg.ap.beacon_interval = 100;
    esp_err_t cfg_err = esp_wifi_set_config(WIFI_IF_AP, &apcfg);
    if (mode_err != ESP_OK || cfg_err != ESP_OK) {
        char d[96];
        snprintf(d, sizeof(d), "FAIL:softap mode=%x cfg=%x", mode_err, cfg_err);
        set_wifi_diag(d);
        return false;
    }
    setup_ap_ = true;
    setup_ap_stop_ms_ = 0;
    return true;
}

void LinkManager::reopen_setup_ap() {
    if (usb_mode_ || setup_ap_) return;
    quiet_disconnect_ = true;
    wifi_trying_ = false;
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(100));
    cache_nearby_ssids();
    if (!configure_setup_ap()) return;
    portal_start(on_portal_wifi);
    portal_holding_sta_ = true;
    char d[120];
    snprintf(d, sizeof(d), "保存的网络不在，配网热点 %s 已打开", device_name_);
    set_wifi_diag(d);
    refresh_ble_adv();
}

void LinkManager::push_portal_status() {
    if (!setup_ap_) return;
    char msg[96];
    int wst = 1;
    if (wifi_state_ == 2) {
        wst = 2;
        snprintf(msg, sizeof(msg), "已连上");
    } else if (wifi_reason_ == 15 || wifi_reason_ == 202 || wifi_reason_ == 204 || wifi_reason_ == 205) {
        wst = 3;
        snprintf(msg, sizeof(msg), "没连上。请确认这是 2.4GHz 网络，并且密码正确");
    } else if (wifi_reason_ == 201) {
        wst = 3;
        snprintf(msg, sizeof(msg), "找不到这个网络，请从下面的列表里重选");
    } else if (wifi_ssid_[0]) {
        snprintf(msg, sizeof(msg), "正在连接 %s", wifi_ssid_);
    } else {
        wst = 0;
        snprintf(msg, sizeof(msg), "请选择下面的网络，或自己填写");
    }
    portal_set_status(wst, ip_str_, msg);
}

void LinkManager::stop_setup_ap() {
    if (!setup_ap_) return;
    setup_ap_ = false;
    setup_ap_stop_ms_ = 0;
    setup_reopen_after_ms_ = now_ms() + 8000;
    quiet_disconnect_ = true;
    portal_stop();
    esp_wifi_set_mode(WIFI_MODE_STA);
    refresh_ble_adv();
    set_wifi_diag("已连接，配网热点已关闭");
}

void LinkManager::set_wifi_diag(const char *diag) {
    snprintf(wifi_diag_, sizeof(wifi_diag_), "%s", diag ? diag : "");
    push_portal_status();
}

// 记录一次内部 RAM 快照：tag=已用KB/空闲KB/最大连续块KB
void LinkManager::mem_snap(char tag) {
    size_t total = heap_caps_get_total_size(MALLOC_CAP_INTERNAL);
    size_t freeb = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
    size_t blk   = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    size_t used = (total > freeb) ? (total - freeb) : 0;
    int n = (int)strlen(mem_snap_);
    if (n < (int)sizeof(mem_snap_) - 16) {
        snprintf(mem_snap_ + n, sizeof(mem_snap_) - n, "%c:%u/%u/%u ",
                 tag, (unsigned)(used / 1024), (unsigned)(freeb / 1024), (unsigned)(blk / 1024));
    }
}

void LinkManager::on_wifi_disconnected(int reason) {
    bool was_up = (wifi_state_ == 2);
    bool quiet = quiet_disconnect_ || reason == 8;
    quiet_disconnect_ = false;
    wifi_trying_ = false;
    set_wifi_ip("");
    if (quiet) {
        // 自己调用的断开，或关掉配网热点时的断开。马上重连，不要把原因码显示给用户。
        wifi_reason_ = 0;
        wifi_state_ = g_has_wifi_ssid ? 1 : 0;
        wifi_next_try_ms_ = now_ms() + (was_up ? 300 : 1500);
        if (!was_up) set_wifi_diag(wifi_ssid_[0] ? "正在连接" : "等待配网");
        return;
    }
    sta_fail_streak_++;
    set_wifi_state(g_has_wifi_ssid ? 1 : 0, reason);
    char d[96];
    snprintf(d, sizeof(d), "连接失败 原因%d，稍后重试", reason);
    set_wifi_diag(d);
    wifi_next_try_ms_ = now_ms() + 5000;
    if (!setup_ap_ && sta_fail_streak_ >= 2 && now_ms() >= setup_reopen_after_ms_) reopen_setup_ap();
}

void LinkManager::on_wifi_got_ip(const char *ip) {
    wifi_trying_ = false;
    set_wifi_ip(ip);
    set_wifi_state(2, 0);
    set_wifi_diag("已连接");
    sta_fail_streak_ = 0;
    // 多留 10 秒，确保手机网页轮询到“配网完成！”绿字后再关闭配网热点
    if (setup_ap_ && setup_ap_stop_ms_ == 0) setup_ap_stop_ms_ = now_ms() + 10000;
}

// 由主循环周期调用：推进配网提交/连接/超时/退避，全程写诊断字段
void LinkManager::wifi_poll() {
    commit_pending_wifi();
    if (usb_mode_ || !g_has_wifi_ssid || portal_holding_sta_) return;
    int64_t now = now_ms();

    if (wifi_state_ == 2) { // 已拿到 IP
        if (wifi_trying_) {
            wifi_trying_ = false;
            set_wifi_diag("已连接");
        }
        if (setup_ap_ && setup_ap_stop_ms_ > 0 && now >= setup_ap_stop_ms_) stop_setup_ap();
        return;
    }

    // 连接中 18s 无 GOT_IP/DISCONNECTED → 强制断开重来
    if (wifi_trying_) {
        if (now - wifi_try_start_ms_ > 18000) {
            wifi_trying_ = false;
            esp_wifi_disconnect();
            set_wifi_diag("连接超时(AP无响应)，稍后重试");
            set_wifi_state(1, 204);
            wifi_next_try_ms_ = now + 5000;
            sta_fail_streak_++;
            if (!setup_ap_ && sta_fail_streak_ >= 2 && now >= setup_reopen_after_ms_) reopen_setup_ap();
        }
        return;
    }

    if (now < wifi_next_try_ms_) return; // 退避等待

    bool started = wifi_connect_direct(this); // 内部会写 wifi_diag_
    // Wi-Fi 从未 init 成功时，esp_wifi_connect 恒返回 0x3001(NOT_INIT)；
    // 此时 stop/start 不会重新 init，硬重启无意义，只退避重试避免刷屏。
    wifi_next_try_ms_ = now + 5000;
    if (started) {
        wifi_trying_ = true;
        wifi_try_start_ms_ = now;
        set_wifi_state(1, 0);
    } else {
        set_wifi_state(1, 0);
    }
}

void LinkManager::set_wifi_state(int st, int reason) {
    wifi_state_ = st;
    if (reason != 0 || st == 2) wifi_reason_ = reason;
}

void LinkManager::set_wifi_ip(const char *ip) {
    snprintf(ip_str_, sizeof(ip_str_), "%s", ip ? ip : "");
    wifi_connected_ = (ip_str_[0] != '\0');
    if (!wifi_connected_) pc_ip_be_ = 0;
}

void LinkManager::set_ble_connected(bool connected, uint16_t conn_handle) {
    ble_connected_ = connected;
    ble_conn_handle_ = conn_handle;
}

const char *LinkManager::conn_badge() const {
    if (usb_mode_) return "USB";
    if (wifi_connected_ && ble_connected_) return "WF+BT";
    if (wifi_connected_) return "WIFI";
    if (ble_connected_) return "BLE";
    return "WAIT";
}

const char *LinkManager::ip_string() const {
    return ip_str_;
}

void LinkManager::send_udp(const char *json_line) {
    if (!wifi_connected_ || udp_sock_ < 0) return;
    struct sockaddr_in dst = {};
    dst.sin_family = AF_INET;
    dst.sin_port = htons(UDP_PORT);
    size_t slen = strlen(json_line);
    // 1) 广播给同局域网里的所有控制软件
    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    sendto(udp_sock_, json_line, slen, 0, (struct sockaddr *)&dst, sizeof(dst));
    // 2) 若已学到电脑 IP，额外单播一份（部分手机热点会拦截局域网广播，但单播 100% 畅通）
    if (pc_ip_be_ != 0) {
        dst.sin_addr.s_addr = pc_ip_be_;
        sendto(udp_sock_, json_line, slen, 0, (struct sockaddr *)&dst, sizeof(dst));
    }
}

void LinkManager::send_ble(const char *json_line) {
    if (!ble_connected_ || g_nus_tx_val_handle == 0 || !json_line) return;
    uint16_t mtu = ble_att_mtu(ble_conn_handle_);
    size_t chunk = (mtu > 23) ? (size_t)(mtu - 3) : 20;
    if (chunk > 240) chunk = 240;
    size_t total = strlen(json_line);
    for (size_t off = 0; off < total; off += chunk) {
        size_t n = (total - off > chunk) ? chunk : (total - off);
        struct os_mbuf *om = ble_hs_mbuf_from_flat(json_line + off, n);
        if (!om) break;
        if (ble_gatts_notify_custom(ble_conn_handle_, g_nus_tx_val_handle, om) != 0) break;
    }
}

void LinkManager::send_announce_to(uint32_t ip_be) {
    if (udp_sock_ < 0 || ip_be == 0) return;
    char safe_ssid[36];
    int j = 0;
    for (int i = 0; wifi_connected_ && wifi_ssid_[i] && j < 32; ++i) {
        char c = wifi_ssid_[i];
        if ((unsigned char)c >= 0x20 && c != '"' && c != '\\') safe_ssid[j++] = c;
    }
    safe_ssid[j] = '\0';
    char buf[300];
    snprintf(buf, sizeof(buf),
             "{\"event\":\"announce\",\"id\":\"%s\",\"name\":\"%s\",\"ip\":\"%s\",\"ssid\":\"%s\",\"ver\":\"%s\",\"udp\":19527,\"tcp\":19528}\n",
             device_id_, device_name_, ip_str_, safe_ssid, FW_VER);
    struct sockaddr_in dst = {};
    dst.sin_family = AF_INET;
    dst.sin_port = htons(UDP_PORT);
    dst.sin_addr.s_addr = ip_be;
    sendto(udp_sock_, buf, strlen(buf), 0, (struct sockaddr *)&dst, sizeof(dst));
}

void LinkManager::send_event(const char *event_name, int faces, int away_sec, bool seated, int occ) {
    char safe_ssid[36];
    int j = 0;
    for (int i = 0; wifi_connected_ && wifi_ssid_[i] && j < 32; ++i) {
        char c = wifi_ssid_[i];
        if ((unsigned char)c >= 0x20 && c != '"' && c != '\\') safe_ssid[j++] = c;
    }
    safe_ssid[j] = '\0';
    char buf[700];
    snprintf(buf, sizeof(buf),
             "{\"event\":\"%s\",\"faces\":%d,\"seated\":%d,\"occ\":%d,\"away_s\":%d,\"mode\":\"%s\",\"ip\":\"%s\",\"ssid\":\"%s\",\"wst\":%d,\"wr\":%d,\"wd\":\"%s\",\"bg\":%d,\"mic\":%d,\"spk\":%d,\"rms\":%d,\"sp\":%d,\"look\":%d,\"look_pk\":%d,\"fa\":%d,\"id\":\"%s\",\"name\":\"%s\",\"ver\":\"%s\"}\n",
             event_name, faces, seated ? 1 : 0, occ, away_sec, conn_badge(), ip_str_, safe_ssid,
             wifi_state_, wifi_reason_, wifi_diag_, bg_ready_ ? 1 : 0,
             v_mic_ok_, v_spk_ok_, v_rms_, v_speech_,
             att_look_now_, att_look_peak_, att_face_area_,
             device_id_, device_name_, FW_VER);
    if (usb_mode_) {
        usb_serial_jtag_write_bytes(buf, strlen(buf), pdMS_TO_TICKS(50));
    } else {
        send_udp(buf);
        send_ble(buf);
    }
}

void LinkManager::handle_rx_line(const char *line, uint32_t reply_ip_be) {
    if (reply_ip_be != 0) pc_ip_be_ = reply_ip_be;
    cJSON *root = cJSON_Parse(line);
    if (!root) return;

    cJSON *cmd = cJSON_GetObjectItem(root, "cmd");
    if (cJSON_IsString(cmd)) {
        if (strcmp(cmd->valuestring, "discover") == 0) {
            send_announce_to(reply_ip_be);
            cJSON_Delete(root);
            return;
        } else if (strcmp(cmd->valuestring, "set_mode") == 0 && on_mode_) {
            cJSON *u = cJSON_GetObjectItem(root, "usb");
            if (cJSON_IsNumber(u)) on_mode_(u->valueint != 0);
        } else if (strcmp(cmd->valuestring, "set_wifi") == 0 && on_wifi_) {
            cJSON *s = cJSON_GetObjectItem(root, "ssid");
            cJSON *p = cJSON_GetObjectItem(root, "pass");
            if (cJSON_IsString(s)) {
                on_wifi_(s->valuestring, cJSON_IsString(p) ? p->valuestring : "");
            }
        } else if (strcmp(cmd->valuestring, "calib_bg") == 0 && on_calib_bg_) {
            on_calib_bg_();
        }
    }

    cJSON *pc = cJSON_GetObjectItem(root, "pc");
    if (cJSON_IsObject(pc) && on_telemetry_) {
        PcTelemetry t;
        t.valid = true;
        cJSON *v;
        if ((v = cJSON_GetObjectItem(pc, "cpu")) && cJSON_IsNumber(v)) t.cpu = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "mem")) && cJSON_IsNumber(v)) t.mem = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "up")) && cJSON_IsNumber(v)) t.up_kb = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "dn")) && cJSON_IsNumber(v)) t.dn_kb = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "dim_s")) && cJSON_IsNumber(v) && v->valueint >= 5) t.dim_sec = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "off_s")) && cJSON_IsNumber(v) && v->valueint >= 15) t.off_sec = v->valueint;
        if ((v = cJSON_GetObjectItem(pc, "time")) && cJSON_IsString(v)) snprintf(t.time_str, sizeof(t.time_str), "%s", v->valuestring);
        if ((v = cJSON_GetObjectItem(pc, "date")) && cJSON_IsString(v)) snprintf(t.date_str, sizeof(t.date_str), "%s", v->valuestring);
        on_telemetry_(t);
    }

    cJSON_Delete(root);
}
