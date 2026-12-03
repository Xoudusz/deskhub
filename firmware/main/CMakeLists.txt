# One board file per target: board.c for the ESP32-S3 4.3B, board_p4.c for the
# ESP32-P4 4.3 (its Wi-Fi comes from esp_wifi_remote, which provides esp_wifi).
if(IDF_TARGET STREQUAL "esp32p4")
    set(board_src "board_p4.c" "audio.c" "wake.c")
    set(board_requires esp_driver_ledc esp_hw_support esp_driver_i2s esp_partition espressif__esp-sr)
else()
    # No speaker codec on the S3 board: sounds are no-ops. No wake word either (wake_none.c).
    set(board_src "board.c" "audio_none.c" "wake_none.c")
    set(board_requires "")
endif()

idf_component_register(
    SRCS "main.c" "logbuf.c" "${board_src}" "hubcfg.c" "wifi_store.c" "display.c" "net.c" "hub_server.c" "hub_dispatch.c" "weather.c" "weather_data.c"
         "ui.c" "ui_home.c" "ui_stats.c" "ui_media.c" "ui_calendar.c" "ui_weather.c" "ui_shortcuts.c" "ui_claude.c" "ui_printer.c" "ui_alert.c" "ui_timer.c" "ui_games.c" "ui_net.c" "ui_github.c" "ui_saver.c" "ui_update.c" "ui_wifi.c" "ui_pair.c" "ota.c" "pair.c" "usb_setup.c" "logos.c" "lv_mem_psram.c" "sounds.c" "voice.c"
    INCLUDE_DIRS "."
    EMBED_FILES "fonts/MaterialIcons-Regular.ttf" "fonts/Inter-Medium.ttf" "fonts/Inter-SemiBold.ttf"
    REQUIRES esp_lcd esp_driver_i2c esp_driver_gpio esp_wifi esp_netif esp_event nvs_flash
             esp_http_server esp_http_client esp-tls json esp_timer app_update esp_app_format bootloader_support esp_driver_uart esp_driver_usb_serial_jtag
             ${board_requires}
)

# Speech models for the wake word (wake.c), ESP32-P4 only. esp-sr packs them into
# build/srmodels/srmodels.bin only when partitions.csv has a "model" line, and it must not have
# one (the partition table is fixed), so its packer runs here. The app embeds the result and
# wake.c copies it to a runtime partition at boot.
if(IDF_TARGET STREQUAL "esp32p4")
    idf_component_get_property(sr_dir espressif__esp-sr COMPONENT_DIR)
    idf_build_get_property(build_dir BUILD_DIR)
    set(sr_image "${build_dir}/srmodels/srmodels.bin")
    add_custom_command(
        OUTPUT "${sr_image}"
        COMMAND ${PYTHON} "${sr_dir}/model/movemodel.py" -d1 "${SDKCONFIG}" -d2 "${sr_dir}" -d3 "${build_dir}"
        DEPENDS "${SDKCONFIG}" "${sr_dir}/model/movemodel.py"
        COMMENT "Packing the speech models (wake word, VAD)"
        VERBATIM)
    add_custom_target(deskhub_srmodels DEPENDS "${sr_image}")
    add_dependencies(${COMPONENT_LIB} deskhub_srmodels)
    target_add_binary_data(${COMPONENT_LIB} "${sr_image}" BINARY)
endif()

# Board variant for the release image picker (build.sh: s3, p4rev1, p4rev3).
if(DEFINED HUB_VARIANT)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE HUB_VARIANT="${HUB_VARIANT}")
endif()

# LVGL calls lv_malloc_core() & co. from lv_mem_psram.c; nothing in main refers
# to them, so make the linker keep that object.
target_link_libraries(${COMPONENT_LIB} INTERFACE "-u lv_malloc_core")
