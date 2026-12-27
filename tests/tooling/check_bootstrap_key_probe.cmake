include("${SOURCE_ROOT}/cmake/KovaBootstrapKeyProbe.cmake")

kova_bootstrap_probe_keys("${CURRENT_COMPILER}" "${SOURCE_ROOT}" supported)
if(NOT supported)
    message(FATAL_ERROR "Current compiler should use the unmodified key implementations")
endif()

if(LEGACY_COMPILER)
    kova_bootstrap_probe_keys("${LEGACY_COMPILER}" "${SOURCE_ROOT}" supported)
    if(supported)
        message(FATAL_ERROR "Legacy compiler should require the key adapters")
    endif()
endif()
