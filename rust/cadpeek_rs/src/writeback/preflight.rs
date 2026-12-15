use acadrust::{CadDocument, DwgWriter, DxfVersion, DxfWriter, EntityType};

pub(crate) fn check_encoding(doc: &CadDocument, dwg: bool) -> Result<(), String> {
    let loss = if dwg {
        let (entities, objects) = inspect_dwg_write_losses(doc, doc.version);
        !entities.is_empty() || !objects.is_empty() || !DwgWriter::write_diagnostics(doc).is_empty()
    } else {
        let writer = DxfWriter::new(doc);
        !writer.omitted_architecture_records().is_empty()
            || !writer.proxy_format_substitutions().is_empty()
    };
    if loss {
        return Err("LOSSY_WRITE_REFUSED: writer would omit or substitute source records".into());
    }
    Ok(())
}

/// Non-destructively inspect which entities/objects in `doc` cannot be encoded cleanly
/// by `acadrust::DwgWriter` at `target_ver` without being stripped.
pub(crate) fn inspect_dwg_write_losses(
    doc: &CadDocument,
    target_ver: DxfVersion,
) -> (
    Vec<(acadrust::Handle, String)>,
    Vec<(acadrust::Handle, String)>,
) {
    use acadrust::entities::ExtendedEntityData;
    use acadrust::objects::{BlockPropertiesTableValue, DynamicBlockData, ObjectType};

    let ver = target_ver;
    let mut bad_entities: Vec<(acadrust::Handle, String)> = Vec::new();
    for e in doc.entities() {
        let h = e.common().handle;
        let bad_reason: Option<String> = match e {
            EntityType::Unknown(u) => {
                if u.raw_dwg_data.is_none()
                    || u.dwg_source_version.is_some_and(|v| v != ver)
                    || ver == DxfVersion::AC1009
                {
                    Some(format!(
                        "custom entity {} (handle {:X})",
                        u.dxf_name,
                        h.value()
                    ))
                } else {
                    None
                }
            }
            EntityType::Extended(ext) => match &ext.data {
                ExtendedEntityData::Arch(d) => {
                    if d.raw_dwg_data.is_none()
                        || d.dwg_source_version.is_some_and(|v| v != ver)
                        || ver == DxfVersion::AC1009
                    {
                        Some(format!(
                            "Arch entity {} (handle {:X})",
                            d.dxf_name,
                            h.value()
                        ))
                    } else {
                        None
                    }
                }
                ExtendedEntityData::Format(d) => {
                    if d.raw_dwg_data.is_none()
                        || d.raw_dwg_version.is_some_and(|v| v != ver)
                        || ver == DxfVersion::AC1009
                    {
                        Some(format!("SPDS format entity (handle {:X})", h.value()))
                    } else {
                        None
                    }
                }
                _ => None,
            },
            _ => None,
        };
        if let Some(r) = bad_reason {
            bad_entities.push((h, r));
        }
    }

    let mut bad_objects: Vec<(acadrust::Handle, String)> = Vec::new();
    for (h, obj) in crate::iter_object_entries_deterministic(doc) {
        let bad_reason: Option<String> = match obj {
            ObjectType::Unknown {
                type_name,
                raw_dwg_data,
                raw_dwg_version,
                ..
            } => {
                if raw_dwg_data.is_none()
                    || raw_dwg_version.is_some_and(|v| v != ver)
                    || ver == DxfVersion::AC1009
                {
                    Some(format!(
                        "custom object {} (handle {:X})",
                        type_name,
                        h.value()
                    ))
                } else {
                    None
                }
            }
            ObjectType::Arch(a) => {
                if a.raw_dwg_data.is_none()
                    || a.raw_dwg_version.is_some_and(|v| v != ver)
                    || ver == DxfVersion::AC1009
                {
                    Some(format!(
                        "Arch object {} (handle {:X})",
                        a.dxf_name,
                        h.value()
                    ))
                } else {
                    None
                }
            }
            ObjectType::DynamicBlock(val) => {
                if let DynamicBlockData::PropertiesTable(tbl) = &val.data {
                    let supported = tbl.fields.iter().all(|field| {
                        matches!(
                            (field.code, &field.value),
                            (90..=99, BlockPropertiesTableValue::Integer(_))
                                | (170..=179, BlockPropertiesTableValue::Integer(_))
                                | (290..=299, BlockPropertiesTableValue::Boolean(_))
                                | (140..=149, BlockPropertiesTableValue::Real(_))
                                | (300..=309, BlockPropertiesTableValue::Text(_))
                                | (340..=349, BlockPropertiesTableValue::Handle(_))
                        )
                    });
                    if !supported {
                        Some(format!(
                            "DynamicBlock PropertiesTable (handle {:X})",
                            h.value()
                        ))
                    } else {
                        None
                    }
                } else {
                    None
                }
            }
            _ => None,
        };
        if let Some(r) = bad_reason {
            bad_objects.push((h, r));
        }
    }
    (bad_entities, bad_objects)
}
