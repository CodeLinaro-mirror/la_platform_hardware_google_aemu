#[tokio::main]
async fn main() {
    emulator_resource_monitor::run_cli().await;
}
