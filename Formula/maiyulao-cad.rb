class MaiyulaoCad < Formula
  desc "卖鱼佬看图王 (Maiyulao CAD) — Pure-Rust standalone CAD (.dwg/.dxf) viewer, renderer, vector PDF, Scene-IR & MCP CLI"
  homepage "https://github.com/daugf2527/maiyulao-cad"
  version "11.3.1"
  license "MIT"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.3.1/maiyulao-cad-v11.3.1-darwin-arm64.tar.gz"
      sha256 "75eada5698a24e1d0888af79f92a1d05f4e30b13527b5364c3dfda98456a3698"
    else
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.3.1/maiyulao-cad-v11.3.1-darwin-x86_64.tar.gz"
      sha256 "ceb2a6bb612db0e5b85bde8edef2d8004c59057968b6cdddf08df9176d674a08"
    end
  end

  on_linux do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.3.1/maiyulao-cad-v11.3.1-linux-aarch64.tar.gz"
      sha256 "4e3138b1391447c70fe2b678eaf1ca14a9f34b38cf4193f136fc42ff4531fee7"
    else
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.3.1/maiyulao-cad-v11.3.1-linux-x86_64.tar.gz"
      sha256 "d12e4a7eb5ccd3a5ab0da01088acb72f49f02904f6e4496b4ee59660d3ccc700"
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
