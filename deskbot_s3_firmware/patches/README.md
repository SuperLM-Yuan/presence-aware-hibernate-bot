# patches —— 托管组件的本地改动

`managed_components/` 已被 `.gitignore` 排除（由 `idf.py` 按 `dependencies.lock` 自动下载），
所以这里保存那些**必须手工应用**的改动，否则重新下载组件后功能会坏。

---

## sccb-ng.c（esp32-camera 组件）

**适用版本**：`espressif/esp32-camera`（见 `dependencies.lock` 的 component_hash `0f38731…`）

**为什么要改**：

本板的 OV3660 在新版 ESP-IDF 的 I2C 主驱动下，`SCCB_Read` 用 repeated-start
（`i2c_master_transmit_receive` 一次完成写寄存器地址 + 读数据）会失败，
表现是相机探测全 0，日志出现 `Camera init failed: 0xFFFFFFFF` / `D:6K`。

**改了什么**：

在 `SCCB_Read()` 里，repeated-start 失败时**回退成 stop/start 两步读**
（先 `i2c_master_transmit` 写寄存器地址，再 `i2c_master_receive` 读数据），
并加了 `ESP_LOGD` 说明重试原因。原版没有这个兜底，直接返回 0。

**如何应用**（删过 managed_components、或换了机器/重新 clone 后）：

```bash
cd deskbot_s3_firmware
# 1. 先让 idf 把组件下载回来（如果还没有）
ninja -C build reconfigure   # 或 idf.py reconfigure

# 2. 覆盖补丁文件
cp patches/sccb-ng.c managed_components/espressif__esp32-camera/driver/sccb-ng.c

# 3. 重新编译
ninja -C build
```

> 注意：组件升级到新版本后，这个补丁可能要重新适配。
> 升级后若出现相机 `0xFFFFFFFF`，先检查这里。
