class MaiyulaoCad < Formula
  desc "卖鱼佬看图王 (Maiyulao CAD) — Pure-Rust standalone CAD (.dwg/.dxf) viewer, renderer, vector PDF, Scene-IR & MCP CLI"
  homepage "https://github.com/daugf2527/maiyulao-cad"
  version "11.5.0"
  license "MIT"

  on_macos do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.5.0/maiyulao-cad-v11.5.0-darwin-arm64.tar.gz"
      sha256 "1b0d4cd8ac5acfe330d5d1464296965e02ca03a6ab9a96960bb72e8031263f17"
    else
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.5.0/maiyulao-cad-v11.5.0-darwin-x86_64.tar.gz"
      sha256 "7bcce3fe27465d6dc7f9ced612008f0723435d525764953a99ba8b85af4e9115"
    end
  end

  on_linux do
    if Hardware::CPU.arm?
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.5.0/maiyulao-cad-v11.5.0-linux-aarch64.tar.gz"
      sha256 "dc0b94c85b8bd82b040615863305b98ab434410c4be86bc0cf879ab2ede2f87c"
    else
      url "https://github.com/daugf2527/maiyulao-cad/releases/download/v11.5.0/maiyulao-cad-v11.5.0-linux-x86_64.tar.gz"
      sha256 "2ec4675622644f92572b8ff3ac9fbe68a12a69ce41095c7f389cd1601ca02744"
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
