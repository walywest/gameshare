import java.util.Properties

plugins { id("com.android.application") }

// The release key lives outside the repo (build.sh makes it once). Without it, a debug signature.
val keys = Properties().apply {
    val f = file(System.getenv("HOMELAB_PHONE_KEYS")
        ?: "${System.getProperty("user.home")}/.local/share/homelab-phone/keystore.properties")
    if (f.isFile) f.inputStream().use { load(it) }
}

android {
    namespace = "lan.homelab.node"
    compileSdk = 36
    defaultConfig {
        applicationId = "lan.homelab.node"
        minSdk = 30
        targetSdk = 34
        versionCode = 3
        versionName = "1.2"
    }
    signingConfigs {
        if (keys.isNotEmpty()) create("release") {
            storeFile = file(keys.getProperty("storeFile"))
            storePassword = keys.getProperty("storePassword")
            keyAlias = keys.getProperty("keyAlias")
            keyPassword = keys.getProperty("keyPassword")
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    lint { checkReleaseBuilds = false; abortOnError = false }
}

dependencies { testImplementation("junit:junit:4.13.2") }
