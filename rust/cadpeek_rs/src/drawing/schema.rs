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
    #[serde(default)]
    pub(super) dimension_styles: Vec<Style>,
    #[serde(default)]
    pub(super) layouts: Vec<Sheet>,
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
    Ellipse {
        center: Point,
        major_axis: Point,
        ratio: f64,
    },
    Spline {
        degree: i32,
        control_points: Vec<Point>,
    },
    Hatch {
        points: Vec<Point>,
        #[serde(default)]
        holes: Vec<Vec<Point>>,
    },
    Mtext {
        at: Point,
        value: String,
        height: f64,
        width: f64,
        #[serde(default)]
        rotation_deg: f64,
    },
    Dimension {
        style: Option<String>,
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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Style {
    pub name: String,
    pub text_height: f64,
    pub arrow_size: Option<f64>,
    pub decimals: Option<i16>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Sheet {
    pub name: String,
    pub paper_mm: Point,
    pub viewports: Vec<View>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct View {
    pub center: Point,
    pub size: Point,
    pub view_center: Point,
    pub view_height: f64,
}
