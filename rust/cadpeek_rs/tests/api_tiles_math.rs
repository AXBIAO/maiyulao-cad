//! Slippy-tile math boundaries and Gauss-Kruger / UTM CRS round trips.
//!
//! Pure-function tests over the public `_rust_core::tiles` API. Projected
//! coordinates are EPSG-defined meters (not CAD drawing units), so the 1 mm
//! tolerance below is a geodetic tolerance, not a CAD-unit assumption.

use _rust_core::tiles::{
    crs_to_wgs84, lonlat_to_mercator, tile_bounds_mercator, wgs84_to_crs, wgs84_to_tile_xy,
};

/// EPSG:3857 half circumference (pi * a, a = 6378137 m).
const HALF_CIRC_M: f64 = std::f64::consts::PI * 6_378_137.0;
/// Upper bound of the Earth's radii of curvature (m): converts degree residuals to meters conservatively.
const R_UPPER_M: f64 = 6_400_000.0;
/// Round-trip tolerance in EPSG-defined projected meters.
const ROUNDTRIP_TOL_M: f64 = 1e-3;
/// Web Mercator latitude limit atan(sinh(pi)) in degrees.
const MERCATOR_LAT_LIMIT: f64 = 85.0511287798066;

const SAMPLE_POINTS: [(f64, f64); 7] = [
    (116.391, 39.907),
    (-73.9857, 40.7484),
    (151.2093, -33.8688),
    (-58.3816, -34.6037),
    (2.2945, 48.8584),
    (-157.8583, 21.3069),
    (28.0473, -26.2041),
];

/// (epsg, central meridian deg, false easting m, false northing m, k0, ellipsoid a m, ellipsoid 1/f, anchor lat deg)
/// taken from the EPSG registry definition of each projected CRS; WGS 84 / UTM and CGCS2000 rows only.
/// Known defect: for Xian 1980 / Beijing 1954 (EPSG 2349..2390, 2422..2442) wgs84_to_crs / crs_to_wgs84
/// apply no datum transformation (WGS84 lon/lat are projected as if they were on the local datum), so until
/// that is fixed those CRSs get no absolute-coordinate assertions here; only round-trip closure
/// (ROUNDTRIP_POINTS, GRID_FAMILIES) and the zone-prefix conventions are asserted for them.
const EPSG_ANCHORS: [(u32, f64, f64, f64, f64, f64, f64, f64); 3] = [
    (32750, 117.0, 500_000.0, 10_000_000.0, 0.9996, 6_378_137.0, 298.257223563, -30.0), // WGS 84 / UTM zone 50S
    (4534, 75.0, 500_000.0, 0.0, 1.0, 6_378_137.0, 298.257222101, 45.0), // CGCS2000 / 3-degree GK CM 75E
    (4554, 135.0, 500_000.0, 0.0, 1.0, 6_378_137.0, 298.257222101, 45.0), // CGCS2000 / 3-degree GK CM 135E
];

/// (epsg, lon, lat): within +-1 deg of the zone central meridian, |lat| <= 45.
const ROUNDTRIP_POINTS: [(u32, f64, f64); 26] = [
    (32750, 116.0, -30.0), (32750, 118.0, -30.0), (32750, 117.5, -5.0), (32750, 116.2, -44.0),
    (4534, 74.0, 20.0), (4534, 76.0, 45.0), (4544, 104.0, 32.5), (4544, 106.0, 32.5),
    (4554, 134.0, 45.0), (4554, 136.0, 20.0), (2349, 74.0, 32.5), (2349, 76.0, 45.0),
    (2360, 107.0, 32.5), (2360, 109.0, 20.0), (2369, 134.0, 45.0), (2369, 136.0, 20.0),
    (2370, 74.0, 20.0), (2370, 76.0, 45.0), (2390, 134.0, 32.5), (2390, 136.0, 45.0),
    (2422, 74.0, 32.5), (2422, 76.0, 20.0), (2432, 104.0, 45.0), (2432, 106.0, 32.5),
    (2442, 134.0, 20.0), (2442, 136.0, 45.0),
];

/// (epsg, false easting) used to build round grid start points for CRS -> WGS84 -> CRS.
const GRID_FAMILIES: [(u32, f64); 11] = [
    (4534, 500_000.0), (4544, 500_000.0), (4554, 500_000.0),
    (2349, 25_500_000.0), (2360, 36_500_000.0), (2369, 45_500_000.0),
    (2370, 500_000.0), (2390, 500_000.0),
    (2422, 500_000.0), (2432, 500_000.0), (2442, 500_000.0),
];

fn deg_residual_m(dlon: f64, dlat: f64, lat: f64) -> f64 {
    (dlat.to_radians() * R_UPPER_M).hypot(dlon.to_radians() * R_UPPER_M * lat.to_radians().cos())
}

/// Meridian arc from the equator to `lat_deg` by composite Simpson (2048 intervals), computed from
/// the EPSG ellipsoid parameters independently of the implementation's truncated series.
fn meridian_arc_m(a: f64, inv_f: f64, lat_deg: f64) -> f64 {
    let f = 1.0 / inv_f;
    let e2 = f * (2.0 - f);
    let phi = lat_deg.to_radians();
    let steps = 2048u32;
    let h = phi / f64::from(steps);
    let rho = |t: f64| a * (1.0 - e2) / (1.0 - e2 * t.sin().powi(2)).powf(1.5);
    let mut sum = rho(0.0) + rho(phi);
    for i in 1..steps {
        let w = if i % 2 == 1 { 4.0 } else { 2.0 };
        sum += w * rho(f64::from(i) * h);
    }
    sum * h / 3.0
}

#[test]
fn tile_xy_world_corners_stay_in_index_range() {
    for z in [0u32, 1, 14, 28] {
        let max = (1u32 << z) - 1;
        assert_eq!(wgs84_to_tile_xy(-180.0, 90.0, z), (0, 0), "z={z} NW corner");
        assert_eq!(wgs84_to_tile_xy(180.0, 90.0, z), (max, 0), "z={z} NE corner");
        assert_eq!(wgs84_to_tile_xy(-180.0, -90.0, z), (0, max), "z={z} SW corner");
        assert_eq!(wgs84_to_tile_xy(180.0, -90.0, z), (max, max), "z={z} SE corner");
        assert_eq!(
            wgs84_to_tile_xy(-180.0, MERCATOR_LAT_LIMIT, z),
            (0, 0),
            "z={z} north Mercator limit"
        );
        assert_eq!(
            wgs84_to_tile_xy(180.0, -MERCATOR_LAT_LIMIT, z),
            (max, max),
            "z={z} south Mercator limit"
        );
    }
}

#[test]
fn zoom_above_28_is_clamped_to_28() {
    let span28 = 2.0 * HALF_CIRC_M / f64::from(1u32 << 28);
    for (lon, lat) in SAMPLE_POINTS {
        let at28 = wgs84_to_tile_xy(lon, lat, 28);
        let b28 = tile_bounds_mercator(28, at28.0, at28.1);
        for z in [29u32, 30, 63, 64, u32::MAX] {
            assert_eq!(wgs84_to_tile_xy(lon, lat, z), at28, "({lon},{lat}) zoom {z} must clamp to 28");
            assert_eq!(tile_bounds_mercator(z, at28.0, at28.1), b28, "zoom {z} bounds must clamp to 28");
        }
        assert!(((b28.2 - b28.0) - span28).abs() <= 1e-6 * span28, "z=28 tile width");
        assert!(((b28.3 - b28.1) - span28).abs() <= 1e-6 * span28, "z=28 tile height");
    }
}

#[test]
fn tile_bounds_contain_point_and_nest_across_zooms() {
    for (lon, lat) in SAMPLE_POINTS {
        let (mx, my) = lonlat_to_mercator(lon, lat);
        for z in [0u32, 1, 5, 12, 20, 27, 28] {
            let (tx, ty) = wgs84_to_tile_xy(lon, lat, z);
            let (xmin, ymin, xmax, ymax) = tile_bounds_mercator(z, tx, ty);
            let tol = 1e-6 * (xmax - xmin);
            assert!(
                xmin - tol <= mx && mx <= xmax + tol && ymin - tol <= my && my <= ymax + tol,
                "({lon},{lat}) z={z} tile ({tx},{ty}) must contain its Mercator point"
            );
        }
        for z in 0u32..28 {
            let (px, py) = wgs84_to_tile_xy(lon, lat, z);
            let (cx, cy) = wgs84_to_tile_xy(lon, lat, z + 1);
            assert_eq!((cx >> 1, cy >> 1), (px, py), "({lon},{lat}) z={z} parent mismatch");
            let p = tile_bounds_mercator(z, px, py);
            let c = tile_bounds_mercator(z + 1, cx, cy);
            let tol = 1e-6 * (c.2 - c.0);
            assert!(
                c.0 >= p.0 - tol && c.2 <= p.2 + tol && c.1 >= p.1 - tol && c.3 <= p.3 + tol,
                "({lon},{lat}) z={z} child tile must nest inside parent"
            );
        }
    }
}

#[test]
fn gauss_kruger_and_utm_match_epsg_definition_anchors() {
    for (epsg, cm, fe, fn_, k0, a, inv_f, anchor_lat) in EPSG_ANCHORS {
        let (e0, n0) = wgs84_to_crs(cm, 0.0, epsg).expect("supported EPSG");
        assert!((e0 - fe).abs() <= 1e-6, "EPSG:{epsg} easting at CM/equator {e0} != FE {fe}");
        assert!((n0 - fn_).abs() <= 1e-6, "EPSG:{epsg} northing at equator {n0} != FN {fn_}");
        let (e1, n1) = wgs84_to_crs(cm, anchor_lat, epsg).expect("supported EPSG");
        let expected_n = fn_ + k0 * meridian_arc_m(a, inv_f, anchor_lat);
        assert!((e1 - fe).abs() <= 1e-6, "EPSG:{epsg} easting on CM {e1} != FE {fe}");
        assert!(
            (n1 - expected_n).abs() <= ROUNDTRIP_TOL_M,
            "EPSG:{epsg} northing on CM at {anchor_lat} deg: {n1} vs k0*M {expected_n}"
        );
        let (lon, lat) = crs_to_wgs84(fe, fn_, epsg).expect("supported EPSG");
        assert!(
            (lon - cm).abs() <= 1e-9 && lat.abs() <= 1e-9,
            "EPSG:{epsg} inverse of (FE, FN) = ({lon}, {lat})"
        );
    }
}

#[test]
fn crs_roundtrip_closure_below_1mm() {
    for (epsg, lon, lat) in ROUNDTRIP_POINTS {
        let (e, n) = wgs84_to_crs(lon, lat, epsg).expect("supported EPSG");
        let (lon2, lat2) = crs_to_wgs84(e, n, epsg).expect("supported EPSG");
        let r = deg_residual_m(lon2 - lon, lat2 - lat, lat);
        assert!(r < ROUNDTRIP_TOL_M, "EPSG:{epsg} WGS84->CRS->WGS84 residual {r} m at ({lon},{lat})");
    }
    let mut grid: Vec<(u32, f64, f64)> =
        vec![(32750, 420_000.0, 6_650_000.0), (32750, 585_000.0, 9_450_000.0)];
    for (epsg, fe) in GRID_FAMILIES {
        grid.push((epsg, fe - 90_000.0, 2_300_000.0));
        grid.push((epsg, fe + 75_000.0, 4_950_000.0));
    }
    for (epsg, x, y) in grid {
        let (lon, lat) = crs_to_wgs84(x, y, epsg).expect("supported EPSG");
        let (x2, y2) = wgs84_to_crs(lon, lat, epsg).expect("supported EPSG");
        let r = (x2 - x).hypot(y2 - y);
        assert!(r < ROUNDTRIP_TOL_M, "EPSG:{epsg} CRS->WGS84->CRS residual {r} m at ({x},{y})");
    }
}

#[test]
fn gauss_kruger_zone_prefix_conventions() {
    // Xian 1980 3-degree zone CRS (EPSG FE = zone * 1e6 + 500000): forward output carries the
    // zone prefix; the inverse also accepts the same easting without the prefix.
    for (epsg, zone, lon, lat) in
        [(2349u32, 25.0, 74.0, 32.5), (2360, 36.0, 107.0, 32.5), (2369, 45.0, 136.0, 20.0)]
    {
        let (e, n) = wgs84_to_crs(lon, lat, epsg).expect("supported EPSG");
        assert_eq!((e / 1e6).floor(), zone, "EPSG:{epsg} easting {e} must carry zone prefix {zone}");
        let local = e - zone * 1e6;
        assert!(local > 0.0 && local < 1e6, "EPSG:{epsg} local easting {local}");
        let (lon_p, lat_p) = crs_to_wgs84(e, n, epsg).expect("supported EPSG");
        let (lon_u, lat_u) = crs_to_wgs84(local, n, epsg).expect("supported EPSG");
        let r = deg_residual_m(lon_u - lon_p, lat_u - lat_p, lat);
        assert!(r < ROUNDTRIP_TOL_M, "EPSG:{epsg} unprefixed inverse differs by {r} m");
    }
    // CM-labelled CRS (EPSG FE = 500000): forward output carries no zone prefix.
    for (epsg, lon, lat) in [
        (4534u32, 74.0, 20.0), (4554, 136.0, 20.0), (2370, 74.0, 20.0), (2390, 136.0, 45.0),
        (2422, 76.0, 20.0), (2442, 134.0, 20.0), (32750, 116.0, -30.0),
    ] {
        let (e, _) = wgs84_to_crs(lon, lat, epsg).expect("supported EPSG");
        assert!(e > 0.0 && e < 1e6, "EPSG:{epsg} easting {e} must not carry a zone prefix");
    }
    // CGCS2000 3-degree CM family (4534..4554): the inverse tolerates an easting that carries the
    // matching 3-degree zone prefix (zone = CM / 3, easting >= 1e7).
    for (epsg, zone, lon, lat) in
        [(4534u32, 25.0, 74.0, 20.0), (4544, 35.0, 106.0, 32.5), (4554, 45.0, 134.0, 45.0)]
    {
        let (e, n) = wgs84_to_crs(lon, lat, epsg).expect("supported EPSG");
        let (lon_u, lat_u) = crs_to_wgs84(e, n, epsg).expect("supported EPSG");
        let (lon_p, lat_p) = crs_to_wgs84(zone * 1e6 + e, n, epsg).expect("supported EPSG");
        let r = deg_residual_m(lon_p - lon_u, lat_p - lat_u, lat);
        assert!(r < ROUNDTRIP_TOL_M, "EPSG:{epsg} prefixed inverse differs by {r} m");
    }
}
