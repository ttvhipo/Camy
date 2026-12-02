import SwiftUI
import AVFoundation

@main
struct CamStreamApp: App {
    var body: some Scene {
        WindowGroup { ContentView().preferredColorScheme(.dark) }
    }
}

struct ContentView: View {
    @StateObject private var cam = CameraManager()

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            PreviewView(session: cam.session).ignoresSafeArea()

            VStack {
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 6) {
                            Circle()
                                .fill(cam.connectedTo == nil ? Color.orange : Color.green)
                                .frame(width: 10, height: 10)
                            Text(cam.connectedTo.map { "Streaming to \($0)" } ?? "Waiting for PC…")
                                .font(.subheadline.bold())
                        }
                        Text(cam.info).font(.caption)
                        Text(cam.addresses).font(.caption2).opacity(0.7)
                    }
                    .foregroundColor(.white)
                    .padding(10)
                    .background(.black.opacity(0.55), in: RoundedRectangle(cornerRadius: 12))
                    Spacer()
                }
                Spacer()
                Picker("Lens", selection: Binding(
                    get: { cam.lens },
                    set: { cam.switchLens(to: $0) })
                ) {
                    ForEach(Lens.allCases) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.segmented)
                .frame(maxWidth: 320)
            }
            .padding()
        }
        .onAppear {
            UIApplication.shared.isIdleTimerDisabled = true
            cam.start()
        }
    }
}

struct PreviewView: UIViewRepresentable {
    let session: AVCaptureSession

    final class V: UIView {
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
        override func layoutSubviews() {
            super.layoutSubviews()
            if let c = previewLayer.connection, c.isVideoRotationAngleSupported(0) {
                c.videoRotationAngle = 0
            }
        }
    }

    func makeUIView(context: Context) -> V {
        let v = V()
        v.previewLayer.session = session
        v.previewLayer.videoGravity = .resizeAspect
        return v
    }
    func updateUIView(_ uiView: V, context: Context) {}
}
