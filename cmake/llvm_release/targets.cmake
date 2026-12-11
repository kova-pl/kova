# Include before LLVM component mapping, or via CMAKE_PROJECT_kova_INCLUDE.
# Link changes wait for ordinary dependency discovery and target creation.
include_guard(GLOBAL)

function(keel_llvm_release_families output)
    set(processor "${CMAKE_SYSTEM_PROCESSOR}")
    if(APPLE AND CMAKE_OSX_ARCHITECTURES)
        list(LENGTH CMAKE_OSX_ARCHITECTURES count)
        if(NOT count EQUAL 1)
            message(FATAL_ERROR "LLVM Release requires exactly one host architecture")
        endif()
        set(processor "${CMAKE_OSX_ARCHITECTURES}")
    endif()
    string(TOLOWER "${processor}" processor)
    if(processor MATCHES "^(arm64|aarch64)$")
        set(host AArch64)
    elseif(processor MATCHES "^(x86_64|amd64|x64)$")
        set(host X86)
    else()
        message(FATAL_ERROR "Unsupported LLVM Release host architecture: ${processor}")
    endif()
    set(${output} "${host};WebAssembly" PARENT_SCOPE)
endfunction()

# The root maps this cache entry before deferred target configuration. Replace
# it now, including when an existing build switches to a reduced LLVM install.
if(CMAKE_BUILD_TYPE STREQUAL "Release")
    keel_llvm_release_families(_keel_release_families)
    set(KEEL_LLVM_TARGETS "${_keel_release_families}" CACHE STRING
        "Release LLVM target families" FORCE)
    set(KEEL_LLVM_TARGETS "${_keel_release_families}")
    unset(_keel_release_families)
endif()

function(keel_llvm_release_check_dependencies families)
    # LTO and distro LLD archives may call InitializeAllTargets. Selecting fewer
    # components cannot remove those references: use a matching LLVM/LLD build.
    foreach(family IN LISTS families)
        if(NOT family IN_LIST LLVM_TARGETS_TO_BUILD)
            message(FATAL_ERROR "LLVM Release dependency is missing target ${family}")
        endif()
    endforeach()
    foreach(family IN LISTS LLVM_TARGETS_TO_BUILD)
        if(NOT family IN_LIST families)
            message(FATAL_ERROR
                "LLVM Release dependency includes ${family}; rebuild LLVM and LLD with "
                "LLVM_TARGETS_TO_BUILD='${families}', BUILD_SHARED_LIBS=OFF and "
                "LLVM_LINK_LLVM_DYLIB=OFF, then set LLVM_DIR and LLD_DIR")
        endif()
    endforeach()
endfunction()

function(keel_llvm_release_check_static)
    set(pending ${ARGN})
    set(visited "")
    while(pending)
        list(POP_FRONT pending dependency)
        if(dependency MATCHES "^\\$<LINK_ONLY:(.*)>$")
            set(dependency "${CMAKE_MATCH_1}")
        endif()
        if(dependency IN_LIST visited)
            continue()
        endif()
        list(APPEND visited "${dependency}")
        if(TARGET "${dependency}")
            if(dependency MATCHES "^(LLVM|lld)")
                get_target_property(kind "${dependency}" TYPE)
                if(dependency STREQUAL "LLVM" OR NOT kind STREQUAL "STATIC_LIBRARY")
                    message(FATAL_ERROR
                        "LLVM Release requires static component libraries; ${dependency} is ${kind}. "
                        "Set LLVM_DIR and LLD_DIR to a matching static host + WebAssembly build")
                endif()
            endif()
            get_target_property(children "${dependency}" INTERFACE_LINK_LIBRARIES)
            if(children)
                list(APPEND pending ${children})
            endif()
        else()
            get_filename_component(name "${dependency}" NAME)
            if(name MATCHES "^(lib)?(LLVM|lld).*\\.(dylib|so|dll)(\\.[0-9.]+)?$"
               OR name MATCHES "^(lib)?LLVM(-[0-9.]+)?\\.(a|lib)$")
                message(FATAL_ERROR "LLVM Release cannot link monolithic/shared dependency ${dependency}")
            endif()
        endif()
    endwhile()
endfunction()

function(keel_configure_llvm_release)
    if(NOT CMAKE_BUILD_TYPE STREQUAL "Release")
        return()
    endif()
    keel_llvm_release_families(families)
    keel_llvm_release_check_dependencies("${families}")
    list(GET families 0 host)
    if(DEFINED LLVM_NATIVE_ARCH AND NOT LLVM_NATIVE_ARCH STREQUAL host)
        message(FATAL_ERROR "LLVM_NATIVE_ARCH=${LLVM_NATIVE_ARCH} does not match Release host ${host}")
    endif()
    if(KEEL_LINK_LLVM_DYLIB)
        message(FATAL_ERROR "KEEL_LINK_LLVM_DYLIB must be OFF for LLVM Release target selection")
    endif()
    if(APPLE)
        set(driver lldMachO)
    elseif(WIN32)
        set(driver lldCOFF)
    else()
        set(driver lldELF)
    endif()
    foreach(dependency IN ITEMS ${driver} lldWasm lldCommon)
        if(NOT TARGET ${dependency})
            message(FATAL_ERROR "LLVM Release requires imported target ${dependency} from LLD_DIR")
        endif()
    endforeach()
    set(components core ${families} support target targetparser mc object asmparser bitreader bitwriter
        lto demangle option debuginfodwarf binaryformat remarks passes symbolize)
    if("LLVMDTLTO" IN_LIST LLVM_AVAILABLE_LIBS OR "dtlto" IN_LIST LLVM_AVAILABLE_LIBS)
        list(APPEND components dtlto)
    endif()
    if("LLVMJITLink" IN_LIST LLVM_AVAILABLE_LIBS OR "jitlink" IN_LIST LLVM_AVAILABLE_LIBS)
        list(APPEND components jitlink)
    endif()
    llvm_map_components_to_libnames(libraries ${components})
    keel_llvm_release_check_static(${driver} lldWasm lldCommon ${libraries})
    set(KEEL_LLVM_TARGETS "${families}" CACHE STRING "Release LLVM target families" FORCE)

    # Replace only LLVM/LLD inputs, preserving the project's runtime and build
    # dependencies. Update both properties: static PRIVATE links also propagate
    # through LINK_ONLY in the interface used by compiler bootstrap consumers.
    foreach(target IN ITEMS keel_llvm_bridge)
        foreach(property IN ITEMS LINK_LIBRARIES INTERFACE_LINK_LIBRARIES)
            get_target_property(previous ${target} ${property})
            if(NOT previous)
                set(previous "")
            endif()
            set(retained "")
            foreach(item IN LISTS previous)
                set(candidate "${item}")
                if(candidate MATCHES "^\\$<LINK_ONLY:(.*)>$")
                    set(candidate "${CMAKE_MATCH_1}")
                endif()
                get_filename_component(name "${candidate}" NAME)
                if(NOT name MATCHES "^(lib)?(LLVM|lld)")
                    list(APPEND retained "${item}")
                endif()
            endforeach()
            set_property(TARGET ${target} PROPERTY ${property} "${retained}")
        endforeach()
        target_link_libraries(${target} PRIVATE ${driver} lldWasm lldCommon ${libraries})
    endforeach()

    # Add the map option after extracting the backend response file. The seed
    # materialization and Stage-1 self-link both consume it; freeze the map only
    # after the Stage-1 command that produces the published compiler succeeds.
    # Later self-links may overwrite self-link.map, but never compiler.map.
    set(test_dir "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/../../tests/dwu/022")
    set(map "${CMAKE_CURRENT_BINARY_DIR}/llvm-release/$<CONFIG>/compiler.map")
    set(link_map "${CMAKE_CURRENT_BINARY_DIR}/llvm-release/$<CONFIG>/self-link.map")
    set(map_script "${CMAKE_CURRENT_FUNCTION_LIST_DIR}/append_link_map.cmake")
    file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/llvm-release/Release")
    if(APPLE)
        set(map_style MachO)
    elseif(WIN32)
        set(map_style COFF)
    else()
        set(map_style ELF)
    endif()
    add_custom_command(OUTPUT "${_keel_backend_rsp}" APPEND
        COMMAND "${CMAKE_COMMAND}" "-DKEEL_RELEASE_RSP=${_keel_backend_rsp}"
            "-DKEEL_RELEASE_MAP=${link_map}" "-DKEEL_RELEASE_MAP_STYLE=${map_style}"
            -P "${map_script}"
        DEPENDS "${map_script}")
    add_custom_command(OUTPUT "${_keel_stage1_exe}" APPEND
        COMMAND "${CMAKE_COMMAND}" -E copy "${link_map}" "${map}"
        DEPENDS "${map_script}")
    find_program(KEEL_LLVM_RELEASE_NODE NAMES node REQUIRED)
    list(JOIN families "," allowed)
    list(JOIN LLVM_ALL_TARGETS "," known)
    add_test(NAME kova_llvm_release_link_map
        COMMAND "${Python3_EXECUTABLE}" -B "${test_dir}/verify_link_map.py"
            "${map}" --allowed "${allowed}" --known "${known}")
    add_test(NAME kova_llvm_release_smoke
        COMMAND "${Python3_EXECUTABLE}" -B "${test_dir}/smoke.py"
            --kova "${_keel_public_exe}" --node "${KEEL_LLVM_RELEASE_NODE}")
    add_test(NAME kova_llvm_release_policy
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover
            -s "${test_dir}" -p "test_*.py")
    set_tests_properties(kova_llvm_release_link_map kova_llvm_release_smoke
        kova_llvm_release_policy
        PROPERTIES LABELS "release;llvm;dwu-022" TIMEOUT 180)
    message(STATUS "LLVM Release target families: ${families}")
endfunction()

cmake_language(DEFER CALL keel_configure_llvm_release)
