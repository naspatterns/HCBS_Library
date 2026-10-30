// visionocr — 이미지들(PDF 페이지 렌더)을 Apple Vision(RecognizeDocumentsRequest)으로 OCR.
//
// 사용법: visionocr <img1.png> [img2.png ...]
// 출력: 이미지별 텍스트를 stdout으로, 이미지 사이에 form feed(\f). 오류는 stderr.
// 렌더링은 호출측에서 pdftoppm으로 수행 (poppler가 이상한 스캔 PDF에 훨씬 강건).
// 요구: macOS 26+ (RecognizeDocumentsRequest — 세로쓰기 일본어 지원)
//
// 빌드: swiftc -parse-as-library -O visionocr.swift -o visionocr

import Foundation
import Vision

@main
struct VisionOCR {
    static func main() async {
        let paths = Array(CommandLine.arguments.dropFirst())
        guard !paths.isEmpty else {
            FileHandle.standardError.write("usage: visionocr <img1> [img2 ...]\n".data(using: .utf8)!)
            exit(1)
        }
        guard #available(macOS 26.0, *) else {
            FileHandle.standardError.write("ERROR: macOS 26+ required\n".data(using: .utf8)!)
            exit(3)
        }
        let request = RecognizeDocumentsRequest()
        let stdout = FileHandle.standardOutput

        for (i, path) in paths.enumerated() {
            let url = URL(fileURLWithPath: path)
            do {
                let observations = try await request.perform(on: url)
                var pageText = ""
                for obs in observations {
                    for paragraph in obs.document.paragraphs {
                        pageText += paragraph.transcript + "\n"
                    }
                }
                stdout.write(pageText.data(using: .utf8)!)
            } catch {
                FileHandle.standardError.write("[\(path)] OCR error: \(error)\n".data(using: .utf8)!)
            }
            if i < paths.count - 1 {
                stdout.write("\u{0C}".data(using: .utf8)!)
            }
        }
    }
}
