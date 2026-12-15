class MaiyulaoCad < Formula
  desc "卖鱼佬看图王 (Maiyulao CAD) — Pure-Rust standalone CAD (.dwg/.dxf) viewer, renderer, vector PDF, Scene-IR & MCP CLI"
  homepage "https://github.com/daugf2527/maiyulao-cad"
  version "11.2.1"
  license "MIT"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.2.1/maiyulao-cad-v11.2.1-darwin-arm64.tar.gz"
      sha256 "72bb146d0b78013f76b27d6fe750117fd76d0904d89816a8388a565b5505a72c"
    else
      version "11.1.0"
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.1.0/maiyulao-cad-v11.1.0-darwin-x86_64.tar.gz"
      sha256 "08f180d3034bf6964c0472e98a64cb51ae7ba7cd392fd707670ee1729a1410fb"
    end
  end

  on_linux do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.2.1/maiyulao-cad-v11.2.1-linux-aarch64.tar.gz"
      sha256 "58cb771c6f98e89997b22d19908750354b74058999f06e13779195b3c45d5ec6"
    else
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.2.1/maiyulao-cad-v11.2.1-linux-x86_64.tar.gz"
      sha256 "ecb008ad96ed09abfe88222c5d081873ff434ca9f471290a33181b43c904476d"
    end
  end

  def install
    bin.install "maiyulao-cad"
    bin.install_symlink "maiyulao-cad" => "cadpeek-rs"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/maiyulao-cad --version")
  end
end
