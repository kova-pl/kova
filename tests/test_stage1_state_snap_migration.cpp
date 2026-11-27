#include "keel/dev/fast_refresh.hpp"
#include "keel/runtime/rt_types.h"
#include "keel/sema/json.hpp"

#include <algorithm>
#include <array>
#include <cstring>
#include <fstream>
#include <iostream>
#include <iterator>
#include <stdexcept>

namespace {

using namespace keel::dev;
using keel::sema::Json;
using keel::view_backend::CodecId;
using keel::view_backend::ViewHostRegistry;
using Bytes = std::vector<uint8_t>;

void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

struct Field {
    StateSchemaField schema;
    uint32_t offset;
};

struct Generation {
    ArtifactContract contract;
    std::vector<Field> fields;
    RefreshView view;
    std::shared_ptr<const ViewHostRegistry> registry;
};

Generation read_generation(const char* path) {
    const std::ifstream input_file(path);
    require(input_file.is_open(), "cannot open compiler schema");
    std::istreambuf_iterator<char> input(input_file.rdbuf());
    const std::string contents(input, {});
    const auto metadata = keel::sema::JsonReader(contents).read();
    const auto& schemas = metadata.at("ui_state_schemas").items();
    require(schemas.size() == 1, "expected a single state schema");
    Generation generation;
    generation.contract.state_layout_fingerprint = metadata.at("state_layout_fingerprint").number<uint64_t>().value();
    const auto hir = keel::view_backend::parse_view_hir_json(contents);
    auto registry = std::make_shared<ViewHostRegistry>();
    registry->target_abi_id = hir.target_abi_id;
    registry->state_layout_fingerprint = hir.state_layout_fingerprint;
    generation.registry = std::move(registry);
    generation.view = {RefreshViewFormat::Kview, keel::view_backend::encode_kview_module(hir)};
    for (const auto& field : schemas.front().at("fields").items()) {
        StateSchemaField schema;
        schema.instance_key = {1, std::nullopt};
        schema.declaring_type = field.at("declaring_type").text();
        schema.field_name = field.at("field_name").text();
        schema.codec_id = field.at("codec_id").number<uint32_t>().value();
        schema.is_signal = field.at("is_signal").flag();
        schema.required = field.at("required").flag();
        if (field.at("has_default").flag()) {
            auto& bytes = schema.default_value.emplace();
            for (const auto& byte : std::get<Json::Array>(field.at("default_value").value))
                bytes.push_back(byte.number<uint8_t>().value());
        }
        generation.fields.push_back({std::move(schema), field.at("offset").number<uint32_t>().value()});
    }
    return generation;
}

// Each generation stores its native AppStore in this aligned buffer.
// The host owns the slot value and restores it under a new-generation handle.
struct SignalHandle {
    uint32_t index;
    uint32_t generation;
    bool operator==(const SignalHandle&) const = default;
};

struct Island {
    alignas(8) std::array<uint8_t, 40> store{};
    SignalHandle handle;
    Bytes signal_value;

    int64_t address() { return reinterpret_cast<int64_t>(store.data()); }

    template<class T>
    T load(uint32_t offset) const {
        T value{};
        require(offset <= store.size() && sizeof(T) <= store.size() - offset, "state load out of bounds");
        std::memcpy(&value, store.data() + offset, sizeof(T));
        return value;
    }

    template<class T>
    void write(uint32_t offset, const T& value) {
        require(offset <= store.size() && sizeof(T) <= store.size() - offset, "state store out of bounds");
        std::memcpy(store.data() + offset, &value, sizeof(T));
    }
};

StateSnapshot export_store(const Island& island, const Generation& generation) {
    StateSnapshot snapshot;
    for (const auto& [schema, offset] : generation.fields) {
        SnapshotField field{
            schema.instance_key, schema.declaring_type, schema.field_name, schema.codec_id, schema.is_signal, {}, {},
        };
        switch (static_cast<CodecId>(schema.codec_id)) {
            case CodecId::SignalHandle8:
                require(schema.is_signal && island.load<SignalHandle>(offset) == island.handle, "unknown signal slot");
                field.shared_signal_id = 42;
                field.value_bytes = island.signal_value;
                break;
            case CodecId::GermanString24: {
                const auto title = island.load<keel_str_t>(offset);
                const auto* text = keel_str_data(&title);
                field.value_bytes.assign(text, text + keel_str_len(title));
                break;
            }
            case CodecId::Bool:
                field.value_bytes = {island.load<uint8_t>(offset)};
                break;
            default:
                throw std::runtime_error("unexpected export codec");
        }
        snapshot.fields.push_back(std::move(field));
    }
    return snapshot;
}

IslandHandle import_store(const StateSnapshot& snapshot, const Generation& generation) {
    require(snapshot.fields.size() == 3, "expected three migrated fields");
    auto island = std::make_shared<Island>();
    for (const auto& value : snapshot.fields) {
        const auto field = std::ranges::find_if(generation.fields, [&](const Field& candidate) {
            return candidate.schema.field_name == value.field_name;
        });
        require(field != generation.fields.end(), "import received a removed field");
        switch (static_cast<CodecId>(value.codec_id)) {
            case CodecId::SignalHandle8:
                require(value.is_signal && value.shared_signal_id == 42, "signal identity was lost");
                island->handle = {2, 4};
                island->signal_value = value.value_bytes;
                island->write(field->offset, island->handle);
                break;
            case CodecId::GermanString24: {
                const auto& text = value.value_bytes;
                require(text.size() <= KEEL_STR_INLINE_CAP, "fixture title should fit inline");
                bool valid = false;
                const auto title = keel_str_from_utf8(text.data(), text.size(), &valid);
                require(valid, "invalid title bytes");
                island->write(field->offset, title);
                break;
            }
            case CodecId::Bool:
                island->write(field->offset, value.value_bytes.at(0));
                break;
            default:
                throw std::runtime_error("unexpected import codec");
        }
    }
    return island;
}

void run(char** args) {
    const auto before = read_generation(args[1]);
    const auto after = read_generation(args[2]);
    auto same = read_generation(args[3]).contract;
    require(classify_refresh_path(before.contract, same) == FastRefreshPath::Path0, "unchanged layout must take Path 0");
    ++same.code_cgu_digest;
    require(classify_refresh_path(before.contract, same) == FastRefreshPath::PathA, "logic edit must take Path A");
    require(classify_refresh_path(before.contract, after.contract) == FastRefreshPath::PathB, "layout edit must take Path B");

    constexpr uint64_t native_probe = 1;
    GenerationLibraryPool pool;
    const auto old_dispatch = DispatchTable::load(pool, 1, args[4], {{native_probe, "init_store"}});
    const auto old_island = std::make_shared<Island>();
    reinterpret_cast<void (*)(int64_t)>(old_dispatch->entries.at(native_probe))(old_island->address());
    old_island->handle = {7, 3};
    old_island->signal_value = {0x39, 0x30, 0, 0};
    AgentStreamSink sink(-1);
    DevIsolationController isolation(1, sink);
    FastRefreshCoordinator coordinator(isolation, {
        1, before.contract, before.view, before.registry, old_dispatch, old_island,
    });
    const auto refresh = coordinator.refresh({
        2, after.contract, after.view,
        [&] { return DispatchTable::load(pool, 2, args[5], {{native_probe, "verify_store"}}); },
        PathBMigration{
            after.registry,
            [&](const void* state, const DispatchTable&) { return export_store(*static_cast<const Island*>(state), before); },
            [&](const StateSnapshot&) {
                StateSchema schema;
                for (const auto& field : after.fields) schema.fields.push_back(field.schema);
                return schema;
            },
            [&](const StateSnapshot& source, const DispatchTable&) { return import_store(source, after); },
            [&](const RefreshGeneration& generation) {
                const auto island = std::static_pointer_cast<Island>(generation.island);
                const auto verify = reinterpret_cast<bool (*)(int64_t)>(generation.dispatch->entries.at(native_probe));
                require(verify(island->address()), "new Keel generation read incorrect imported fields");
            },
        },
    });
    if (!refresh) throw std::runtime_error(refresh.diagnostic);
    require(refresh.path == FastRefreshPath::PathB, "coordinator did not publish through Path B");
    auto frame = coordinator.begin_frame();
    require(frame && frame->state().generation == 2, "new generation was not published");
    const auto island = std::static_pointer_cast<Island>(frame->state().island);
    require(island->signal_value == old_island->signal_value, "signal value was lost");
}

} // namespace

int main(int argc, char** argv) {
    try {
        require(argc == 6, "expected three schema paths and two generation libraries");
        run(argv);
    } catch (const std::exception& error) {
        std::cerr << "Stage-1 state migration: " << error.what() << '\n';
        return 1;
    }
    return 0;
}
