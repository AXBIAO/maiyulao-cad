use serde::Deserialize;

pub(super) type Point = [f64; 2];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Drawing {
    pub(super) units: String,
    #[serde(default)]
    pub(super) layers: Vec<LayerSpec>,
    #[serde(default)]
    pub(super) blocks: Vec<Block>,
    pub(super) entities: Vec<Item>,
    pub(super) dimension_height: Option<f64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct LayerSpec {
    pub(super) name: String,
    pub(super) color: u8,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Block {
    pub(super) name: String,
    pub(super) entities: Vec<Item>,
}

#[derive(Deserialize)]
pub(super) struct Item {
    pub(super) layer: Option<String>,
    #[serde(flatten)]
    pub(super) shape: Shape,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Shape {
    Line {
        from: Point,
        to: Point,
    },
    Rect {
        from: Point,
        to: Point,
    },
    Polyline {
        points: Vec<Point>,
        #[serde(default)]
        closed: bool,
    },
    Circle {
        center: Point,
        radius: f64,
    },
    Arc {
        center: Point,
        radius: f64,
        start_deg: f64,
        end_deg: f64,
    },
    Text {
        at: Point,
        value: String,
        height: f64,
        #[serde(default)]
        rotation_deg: f64,
    },
    Insert {
        block: String,
        at: Point,
        #[serde(default)]
        rotation_deg: f64,
        scale: Option<f64>,
    },
    Dimension {
        from: Point,
        to: Point,
        axis: Axis,
        offset: f64,
    },
}

#[derive(Deserialize, Clone, Copy)]
#[serde(rename_all = "lowercase")]
pub(super) enum Axis {
    X,
    Y,
}
