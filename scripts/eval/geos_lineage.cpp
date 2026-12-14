// Offline only. Use the same GEOS version as the Shapely replay.
// Keep SegmentString context before edge deduplication.
#include <geos/noding/IteratedNoder.h>
#include <geos/noding/snapround/SnapRoundingNoder.h>
#include <geos/noding/NodedSegmentString.h>
#include <geos/geom/PrecisionModel.h>
#include <cmath>
#include <cstdlib>
#include <iomanip>
#include <iostream>
#include <memory>
#include <vector>

int main(int argc, char** argv) {
    using namespace geos::geom;
    using namespace geos::noding;
    if (argc > 2) return 2;
    double grid = 0;
    if (argc == 2) {
        char* end = nullptr;
        grid = std::strtod(argv[1], &end);
        if (*end || !std::isfinite(grid) || grid <= 0 || !std::isfinite(1.0 / grid)) return 2;
    }
    size_t count;
    if (!(std::cin >> count) || !count) return 2;
    std::vector<size_t> ids(count);
    std::vector<std::unique_ptr<NodedSegmentString>> owners;
    SegmentString::NonConstVect input;
    for (size_t i = 0; i < count; ++i) {
        CoordinateXY a, b;
        if (!(std::cin >> a.x >> a.y >> b.x >> b.y)) return 2;
        auto seq = std::make_unique<CoordinateSequence>(0, false, false);
        seq->add(a);
        seq->add(b);
        ids[i] = i;
        owners.push_back(std::make_unique<NodedSegmentString>(
            seq.release(), false, false, &ids[i]));
        input.push_back(owners.back().get());
    }
    const auto pm = grid ? PrecisionModel(1.0 / grid) : PrecisionModel();
    std::unique_ptr<Noder> noder;
    if (grid) noder = std::make_unique<snapround::SnapRoundingNoder>(&pm);
    else noder = std::make_unique<IteratedNoder>(&pm);
    noder->computeNodes(&input);
    std::unique_ptr<SegmentString::NonConstVect> parts(noder->getNodedSubstrings());
    std::cout << std::setprecision(17);
    for (auto* part : *parts) {
        std::unique_ptr<SegmentString> guard(part);
        const auto* id = static_cast<const size_t*>(part->getData());
        if (!id || *id >= count) return 3;
        const auto& seq = *part->getCoordinates();
        for (size_t i = 1; i < seq.size(); ++i) {
            const auto& a = seq.getAt<CoordinateXY>(i - 1);
            const auto& b = seq.getAt<CoordinateXY>(i);
            std::cout << *id << ' ' << a.x << ' ' << a.y << ' '
                      << b.x << ' ' << b.y << '\n';
        }
    }
    return std::cout ? 0 : 4;
}
