use std::path::PathBuf;

use clap::Parser;

#[derive(Parser, Debug, Clone)]
#[command(
    author,
    version,
    about = "Cross-platform Android Emulator & Device Resource Monitor",
    long_about = None
)]
pub(crate) struct Args {
    #[arg(short = '1', long)]
    pub(crate) once: bool,

    #[arg(long)]
    pub(crate) no_summary: bool,

    #[arg(long)]
    pub(crate) csv: bool,

    #[arg(short, long, default_value = ".")]
    pub(crate) out_dir: PathBuf,

    #[arg(short, long, default_value_t = 2.0)]
    pub(crate) interval: f64,

    #[arg(long)]
    pub(crate) headless: bool,

    #[arg(long, default_value_t = 5)]
    pub(crate) auto_save_interval: u32,

    #[arg(long, num_args = 0..=1, default_missing_value = "")]
    pub(crate) netsim_pcap: Option<String>,

    #[arg(long, default_value_t = 500)]
    pub(crate) netsim_pcap_max_mb: u64,

    #[arg(long)]
    pub(crate) no_netsim_log: bool,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            once: false,
            no_summary: false,
            csv: false,
            out_dir: PathBuf::from("."),
            interval: 2.0,
            headless: false,
            auto_save_interval: 5,
            netsim_pcap: None,
            netsim_pcap_max_mb: 500,
            no_netsim_log: false,
        }
    }
}
