fn main() {
    tauri_build::build();

    // The integration tests and examples link tauri too, and Windows loads its common
    // controls only for a binary carrying the app manifest; tauri-build
    // embeds it in the app binary alone.
    let resource = std::path::Path::new(&std::env::var("OUT_DIR").unwrap()).join("libresource.a");
    if resource.exists() {
        println!("cargo:rustc-link-arg-tests={}", resource.display());
        println!("cargo:rustc-link-arg-examples={}", resource.display());
    }
}
