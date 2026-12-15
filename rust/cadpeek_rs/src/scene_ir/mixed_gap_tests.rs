use super::*;
use crate::transform::Mat4;
use acadrust::types::Vector3;

#[test]
fn frame_checks_every_bound_and_uses_the_nearest_origin() {
    let e = |bbox| SceneEntity { bbox, ..Default::default() };
    let a = e([-3., -9., 2., -7.]);
    let b = e([-1., -8., 3., -1.]);
    let frame = PartitionFrame::new([&a, &b].into_iter()).unwrap();
    assert_eq!(frame.offset, [0., -1.]);
    assert_eq!(frame.diag, 10.);
    for invalid in [f64::NAN, f64::INFINITY, 1e16] {
        let bad = e([invalid, -2., 4., -1.]);
        assert_eq!(PartitionFrame::new([&a, &bad].into_iter()).err(), Some("bbox"));
    }
    assert_eq!(PartitionFrame::new([&e([0.; 4])].into_iter()).err(), Some("scale"));
}

#[cfg(feature = "engine-eval")]
#[test]
fn framed_children_keep_the_parent_scale_and_reject_foreign_rows() {
    use acadrust::{entities::Line, CadDocument, EntityType};
    let mut doc = CadDocument::new();
    for (x, y, u, v) in [(4., 5., 6., 7.), (4., 7., 6., 5.),
                          (-4., 1., 100., 4.), (4., 10., 20., 2.)] {
        doc.add_entity(EntityType::Line(Line::from_coords(x, y, 0., u, v, 0.))).unwrap();
    }
    let scene = build_normalized_scene_with_opts(&doc, None, "Model", false, &[]).unwrap();
    let audit = audit_partition(&scene, &[0, 1, 2]).unwrap();
    let g = &audit(&[0, 1]).unwrap()["geometry"];
    assert_eq!(g["offset"], json!([0., 1.]));
    assert_eq!(g["vertex_tolerance"], json!(512. * f64::EPSILON * 104_f64.hypot(6.)));
    assert_eq!(g["hits"].as_array().unwrap().len(), 1);
    assert_eq!(audit(&[1, 3]).unwrap_err(), "foreign_group");
    assert_eq!(audit(&[1, 1]).unwrap_err(), "invalid_group");
    assert_eq!(audit(&[usize::MAX]).unwrap_err(), "invalid_group");
}

#[test]
fn quadratic_contacts_across_units() {
    // y = 2t(1-t) and y = 3/8 meet at t = 1/4 and 3/4.
    for scale in [1., 1e-3, 1e-6, 1e3, 1e6] {
        let piece = |row, heights: [f64; 3]| {
            let points = heights.into_iter().enumerate()
                .map(|(i, h)| Point3::new(i as f64 * scale / 2., h * scale, 1.))
                .collect();
            Piece {
                row,
                span: 0,
                curve: Curve::try_new(2, points, vec![0., 0., 0., 1., 1., 1.]).unwrap(),
                domain: [0., 1.],
                conic: None,
                cuts: vec![],
            }
        };
        let mut parts = [piece(0, [0., 1., 0.]), piece(1, [0.375; 3])];
        let count = solve_intersections(
            &mut parts, scale * 1e-10, scale * 512. * f64::EPSILON, &mut vec![], None,
        ).unwrap();
        assert_eq!(count, 2);
        assert!(parts.iter().all(|p| p.cuts.is_empty()));
        let hits = intersections(&mut parts, scale * 1e-10, scale * 512. * f64::EPSILON,
            &mut vec![]).unwrap_or_else(|e| panic!("{scale}: {e}"));
        assert_eq!(hits.len(), 2, "scale={scale}: {hits:?}");
        for (h, expected) in hits.iter().zip([0.25, 0.75]) {
            for t in h["parameters"].as_array().unwrap() {
                assert!((t.as_f64().unwrap() - expected).abs() < 1e-10);
            }
        }
    }
}

// Reapply the transform to native data. Subtracting the INSERT translation
// from world points would leave coincident centers coincident.
fn place(e: &SceneEntity, transform: Mat4) -> SceneEntity {
    use spatial::Geometry;
    let v = |[x, y, z]: [f64; 3]| Vector3::new(x, y, z);
    let mut out = match *e.spatial.as_ref().unwrap().geometry {
        Geometry::Circular {
            center,
            radius,
            normal,
            angles: [a, b],
            ..
        } => conic_geometry(
            transform
                .project_circle(v(center), radius, v(normal), a, b)
                .unwrap(),
            &mut Default::default(),
        )
        .unwrap(),
        Geometry::Line { ends, .. } => {
            let points = ends.map(|p| {
                let p = transform.transform_point(v(p));
                [p.x, p.y]
            });
            SceneEntity {
                bbox: bbox_from_points(&points).unwrap(),
                points: points.to_vec(),
                ..Default::default()
            }
        }
        _ => panic!("unexpected entity in gap fixture"),
    };
    out.etype.clone_from(&e.etype);
    out
}

#[test]
fn canteen_concentric_gap_replay() {
    use crate::render::{PixelProjector, Viewport};
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/public_dwgs/canteen.dwg");
    let scene = load_or_build_scene_with_rotate(path.to_str().unwrap(), "Model", false).unwrap();
    let mut groups = vec![
        (
            "",
            "9ED02 9ED03 9ED06 9ED07 9ED08 9ED09 9ED0A 9ED0B 9ED0C 9ED0D",
        ),
        (
            "",
            "9ED6F 9ED70 9ED73 9ED74 9ED75 9ED76 9ED77 9ED78 9ED79 9ED7A",
        ),
    ];
    for id in ["58820", "58821", "58822", "58833", "58F9A", "A318A"] {
        groups.push((id, "A1629 A162A A162B A162C A162D A162E A162F A1630 A1637 A1639 A163A A1647 A1648 A164A A164B A164C"));
        groups.push((id, "A1631 A1632 A1633 A1634 A1635 A1636 A163E A163F A1640 A1641 A1642 A1643 A1644 A1645 A1646 A1649"));
    }
    for (id, handles) in groups {
        let path: Vec<_> = id.split_whitespace().collect();
        let rows: Vec<_> = scene
            .entities
            .iter()
            .filter(|e| {
                e.source_document_id == 0
                    && e.insert_handle_path.as_ref() == path
                    && handles.split_whitespace().any(|h| h == e.handle_hex)
            })
            .collect();
        let mut actual: Vec<_> = rows.iter().map(|e| e.handle_hex.as_str()).collect();
        actual.sort_unstable();
        assert_eq!(actual, handles.split_whitespace().collect::<Vec<_>>());
        let reason = "concentric_gap_below_precision";
        assert_eq!(partition(&rows).unwrap_err(), reason);
        let base = rows[0].spatial.as_ref().unwrap().matrix();
        assert!(rows
            .iter()
            .all(|e| e.spatial.as_ref().unwrap().matrix() == base));
        for (case, matrix) in [
            ("original", base),
            ("local", Mat4::IDENTITY),
            ("translate", Mat4::translation(1e6, -1e6, 0.).mul(&base)),
            ("rotate", Mat4::rotation_z(0.37).mul(&base)),
            ("meters", Mat4::scale(0.001, 0.001, 0.001).mul(&base)),
        ] {
            let placed: Vec<_> = rows.iter().map(|e| place(e, matrix)).collect();
            assert_eq!(
                partition(&placed.iter().collect::<Vec<_>>()).err(),
                Some(reason),
                "{case}: {id} {handles}"
            );
        }
        let points: Vec<_> = rows.iter().flat_map(|e| e.points.iter().copied()).collect();
        let [x, y, u, v] = bbox_from_points(&points).unwrap();
        for px in [320, 960] {
            let vp = Viewport::new((x, y, u, v), px, 0.);
            let (w, h) = vp.dims();
            let mut pix = tiny_skia::Pixmap::new(w, h).unwrap();
            for e in &rows {
                crate::render::stroke_projected(
                    &mut pix,
                    &vp,
                    &e.points,
                    false,
                    (211, 55, 25),
                    255,
                    2.,
                    None,
                    None,
                );
            }
            assert!(pix.pixels().iter().any(|p| p.alpha() != 0));
            assert_eq!(partition(&rows).unwrap_err(), reason);
        }
    }
}
