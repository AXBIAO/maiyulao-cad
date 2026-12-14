//! Only for the trusted public fixture set. Keep decoder output separate
//! from model-space visibility, projections and derived rows.
use super::*;
use std::fs::{File, OpenOptions};

fn create(path: &Path, name: &str) -> BufWriter<File> {
    BufWriter::new(
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path.join(name))
            .unwrap(),
    )
}

#[test]
#[ignore = "writes full decoder and scene records to CAD_SOURCE_OUT"]
fn public_inventory() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/public_dwgs");
    let out = std::path::PathBuf::from(std::env::var_os("CAD_SOURCE_OUT").unwrap());
    std::fs::create_dir(&out).unwrap();
    let mut files = vec![];
    for dir in [&root, &root.join("xref_office")] {
        files.extend(
            std::fs::read_dir(dir)
                .unwrap()
                .map(|x| x.unwrap().path())
                .filter(|p| p.extension().is_some_and(|s| s == "dwg")),
        );
    }
    files.sort();
    assert_eq!(files.len(), 15);
    for path in files {
        let name = path.file_name().unwrap().to_str().unwrap();
        let folder = out.join(name);
        std::fs::create_dir(&folder).unwrap();
        let result = DwgReader::from_file(&path)
            .unwrap()
            .read_with_stats()
            .unwrap();
        let doc = result.document;
        let mut raw = create(&folder, "entities.jsonl");
        for e in doc.entities() {
            let h = e.common().handle.value();
            writeln!(
                raw,
                "{}",
                json!({"handle":format!("{h:X}"),"type":e.as_entity().entity_type(),
              "entity":e,"has_raw_record":e.common().raw_record.is_some()})
            )
            .unwrap();
        }
        raw.flush().unwrap();
        let mut blocks = create(&folder, "blocks.jsonl");
        for b in doc.block_records.iter() {
            writeln!(blocks, "{}", json!(b)).unwrap();
        }
        blocks.flush().unwrap();
        let mut refs = HashMap::new();
        for b in doc
            .block_records
            .iter()
            .filter(|b| b.flags.is_xref || b.flags.is_xref_overlay)
        {
            let target = b.xref_path.rsplit(['/', '\\']).next().unwrap();
            if target == "Landscaping_REV1.dwg" && name == "new-office-layout-with-xref.dwg" {
                refs.insert(target.to_owned(), read_public(&path.with_file_name(target)));
            }
        }
        let scene =
            load_or_build_scene_with_rotate(path.to_str().unwrap(), "Model", false).unwrap();
        let inv = Inventory::read(&doc, &refs);
        let mut rows = create(&folder, "scene.jsonl");
        for (index, e) in scene.entities.iter().enumerate() {
            let arc = e.projected_arc.as_ref().map(
                |a| json!({"center":a.center,"u":a.u,"v":a.v,"start":a.start,"sweep":a.sweep}),
            );
            writeln!(
                rows,
                "{}",
                json!({"row":index,"item":e,"arc":arc,"spline":e.spline_map,
                "representation":e.representation,"spatial":e.spatial.as_ref(),
                "line_xyz":e.spatial.as_ref().and_then(|s|s.line())})
            )
            .unwrap();
        }
        rows.flush().unwrap();
        let mut native = create(&folder, "instances.jsonl");
        for ((handle, chain), s) in &inv.leaves {
            let world = |v: Vector3| {
                let q = s.world.apply(v);
                [q.x, q.y, q.z]
            };
            let line = match s.entity {
                EntityType::Line(l) => Some([world(l.start), world(l.end)]),
                _ => None,
            };
            writeln!(native,"{}",json!({"handle":format!("{handle:X}"),"path":chain,"source":s.file,"world":s.world.matrix.m,"line_xyz":line,"type":s.kind(),"layer":s.layer,"blocks":s.blocks})).unwrap();
        }
        native.flush().unwrap();
        let mut report = create(&folder, "document.json");
        writeln!(
            report,
            "{}",
            json!({"stats":result.stats,"units":scene.units,"insertions":scene.block_instances,
            "insbase":doc.header.model_space_insertion_base,"truncated":scene.truncated,
            "missing_refs":scene.missing_xref_blocks,"cycles":scene.cycle_refs_count,
            "invalid":scene.invalid_entities_skipped,"depth":scene.depth_truncated_count})
        )
        .unwrap();
        report.flush().unwrap();
        println!(
            "{name} decoded={} visible={} scene={}",
            doc.entities().count(),
            inv.leaves.len(),
            scene.entities.len()
        );
    }
}
