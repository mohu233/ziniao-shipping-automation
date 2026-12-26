#include "mainwindow.h"
#include "amazonshipmentdialog.h"
#include "productindexdialog.h"
#include "pythonruntime.h"
#include "workbenchconfigdialog.h"
#include "ui_mainwindow.h"

#include <QButtonGroup>
#include <QCoreApplication>
#include <QDesktopServices>
#include <QDir>
#include <QFile>
#include <QFileDialog>
#include <QFileInfo>
#include <QHeaderView>
#include <QJsonArray>
#include <QListWidgetItem>
#include <QMessageBox>
#include <QPlainTextEdit>
#include <QProcessEnvironment>
#include <QRegularExpression>
#include <QSettings>
#include <QSignalBlocker>
#include <QStandardPaths>
#include <QTableWidgetItem>
#include <QTextCursor>
#include <QTextDocument>
#include <QUrl>

namespace {

struct Attachment
{
    QString title;
    QString filter;
};

struct Stage
{
    QString title;
    QString description;
    QString handoff;
    QVector<Attachment> files;
};

const QVector<Stage> stages = {
    {
        QStringLiteral("装箱表校验"),
        QStringLiteral("选取扫码导出的装箱表和运输方式，核对 SKU、件数与箱数。"),
        {},
        {}
    },
    {
        QStringLiteral("Amazon 货件"),
        QStringLiteral("启动 001 在紫鸟创建 Amazon 货件，或登记已有的结果表。"),
        QStringLiteral("在紫鸟确认发货后，新结果会自动登记到本批。可进入报关步骤按 FBA 继续核对。"),
        {{QStringLiteral("001 Amazon 结果表"), QStringLiteral("Excel 工作簿 (*.xlsx)")}}
    },
    {
        QStringLiteral("报关草单与索引"),
        QStringLiteral("按 FBA 核对装箱资料和产品索引，选定报关分组后预览申报项并生成文件。"),
        {},
        {}
    },
    {
        QStringLiteral("领星装箱与交接"),
        QStringLiteral("按 STA 和 FBA 从领星取得原版装箱资料，再核对跨境通交接所用的文件。"),
        QStringLiteral("拆成多票时，可登记领星批量导出的 ZIP。上传和保存前逐票复核 FBA 号、箱数及件数。"),
        {
            {QStringLiteral("004 领星装箱单或 ZIP"), QStringLiteral("装箱资料 (*.xlsx *.zip)")},
            {QStringLiteral("005 跨境通交接回执"), QStringLiteral("交接资料 (*.xlsx *.xls *.pdf *.csv *.txt)")}
        }
    },
    {
        QStringLiteral("物流下单文件"),
        QStringLiteral("登记 006 已生成的海运货代下单表，查看并对照逐票装箱资料。"),
        QStringLiteral("当前 006 用于生成海运 Excel 下单文件。实际提交货代前，核对目的仓、参考号、渠道及逐箱资料。"),
        {{QStringLiteral("006 海运物流下单表"), QStringLiteral("Excel 工作簿 (*.xlsx)")}}
    }
};

bool isProjectDirectory(const QString &path)
{
    return !path.isEmpty() && QFileInfo(QDir(path).filePath(QStringLiteral("001刷仓库.py"))).isFile();
}

QString findProjectDirectory()
{
    const QString existingWorkspace = QStringLiteral("E:/文件/刷仓库");
    const QString bundledEngine = QDir(QCoreApplication::applicationDirPath()).filePath(QStringLiteral("engine"));
    if (isProjectDirectory(bundledEngine)) {
        return QDir::toNativeSeparators(isProjectDirectory(existingWorkspace) ? existingWorkspace : bundledEngine);
    }

    const QStringList roots = {
        QDir::currentPath(),
        QCoreApplication::applicationDirPath(),
        existingWorkspace
    };
    for (const QString &root : roots) {
        QDir directory(root);
        do {
            if (isProjectDirectory(directory.absolutePath()))
                return QDir::toNativeSeparators(directory.absolutePath());
        } while (directory.cdUp());
    }
    return {};
}

QString defaultPython()
{
    const QString bundled = QDir(QCoreApplication::applicationDirPath()).filePath(QStringLiteral("python/python.exe"));
    if (QFileInfo(bundled).isFile())
        return QDir::toNativeSeparators(bundled);

    for (const QString &name : {QStringLiteral("python"), QStringLiteral("python3")}) {
        const QString executable = QStandardPaths::findExecutable(name);
        if (!executable.isEmpty() && !executable.contains(QStringLiteral("WindowsApps"), Qt::CaseInsensitive))
            return QDir::toNativeSeparators(executable);
    }
    return {};
}

void setLogText(QPlainTextEdit *log, const QString &text)
{
    log->setPlainText(text);
    log->moveCursor(QTextCursor::End);
}

}

MainWindow::MainWindow(QWidget *parent)
    : QMainWindow(parent)
    , ui(new Ui::MainWindow)
{
    ui->setupUi(this);
    ui->transportMode->addItem(tr("海运"), QStringLiteral("sea"));
    ui->transportMode->addItem(tr("空运"), QStringLiteral("air"));

    QSettings settings;
    const QString configuredPython = settings.value(QStringLiteral("engine/python")).toString();
    const bool missingInterpreter = configuredPython.isEmpty()
        || (QDir::isAbsolutePath(configuredPython) && !QFileInfo(configuredPython).isFile());
    ui->pythonPath->setText(missingInterpreter ? defaultPython() : configuredPython);
    const QString configuredRoot = settings.value(QStringLiteral("engine/root")).toString();
    ui->projectPath->setText(isProjectDirectory(configuredRoot) ? configuredRoot : findProjectDirectory());
    ui->productIndexPath->setText(QDir::toNativeSeparators(settings.value(QStringLiteral("engine/productIndex")).toString()));
    ui->productIndexPath->setPlaceholderText(QDir::toNativeSeparators(productIndexPath({})));
    const int rememberedMode = ui->transportMode->findData(settings.value(QStringLiteral("batch/mode"), QStringLiteral("sea")));
    if (rememberedMode >= 0)
        ui->transportMode->setCurrentIndex(rememberedMode);

    auto *navigation = new QButtonGroup(this);
    navigation->setExclusive(true);
    navigation->addButton(ui->workbenchNav, static_cast<int>(Page::Workbench));
    navigation->addButton(ui->guideNav, static_cast<int>(Page::Guide));
    navigation->addButton(ui->settingsNav, static_cast<int>(Page::Settings));
    connect(navigation, &QButtonGroup::idClicked, this, [this](int id) {
        showPage(static_cast<Page>(id));
    });

    for (const Stage &stage : stages) {
        auto *item = new QListWidgetItem(stage.title, ui->stageList);
        item->setSizeHint(QSize(0, 50));
        attachments_.append(QStringList());
        attachments_.last().resize(stage.files.size());
    }

    ui->artifactTable->horizontalHeader()->setSectionResizeMode(0, QHeaderView::ResizeToContents);
    ui->artifactTable->horizontalHeader()->setSectionResizeMode(1, QHeaderView::Stretch);
    ui->artifactTable->verticalHeader()->hide();
    ui->artifactTable->verticalHeader()->setDefaultSectionSize(34);
    ui->validationLog->document()->setMaximumBlockCount(1200);

    connect(ui->stageList, &QListWidget::currentRowChanged, this, &MainWindow::showStage);
    connect(ui->artifactTable, &QTableWidget::itemSelectionChanged, this, &MainWindow::refreshActions);
    connect(ui->artifactTable, &QTableWidget::cellDoubleClicked, this, [this] {
        const int step = ui->stageList->currentRow();
        const int row = ui->artifactTable->currentRow();
        if (step > 0 && row >= 0 && row < attachments_.at(step).size()
            && !attachments_.at(step).at(row).isEmpty()) {
            openArtifact();
        } else {
            selectArtifact();
        }
    });

    connect(ui->customsPage, &CustomsPage::scanRequested, this, [this] {
        selectScanWorkbook();
        ui->stageList->setCurrentRow(2);
    });
    connect(ui->customsPage, &CustomsPage::amazonSelected, this, [this](const QString &path) {
        attachments_[1][0] = path;
        syncCustomsContext();
        refreshBatch();
    });
    connect(ui->customsPage, &CustomsPage::amazonAutomationRequested, this, &MainWindow::runAmazonShipment);
    connect(ui->runAmazonButton, &QPushButton::clicked, this, &MainWindow::runAmazonShipment);
    connect(ui->customsPage, &CustomsPage::statusChanged, this, &MainWindow::refreshBatch);
    connect(ui->customsPage, &CustomsPage::busyChanged, this, &MainWindow::refreshActions);
    connect(ui->pickScanButton, &QPushButton::clicked, this, &MainWindow::selectScanWorkbook);
    connect(ui->transportMode, &QComboBox::currentIndexChanged, this, [this] {
        QSettings().setValue(QStringLiteral("batch/mode"), ui->transportMode->currentData());
        invalidateValidation();
    });
    connect(ui->validateButton, &QPushButton::clicked, this, [this] { validate(false); });
    connect(ui->demoButton, &QPushButton::clicked, this, [this] { validate(true); });
    connect(ui->stopButton, &QPushButton::clicked, this, &MainWindow::stopValidation);
    connect(ui->guideSettingsButton, &QPushButton::clicked, this, [this] { showPage(Page::Settings); });
    connect(ui->selectArtifactButton, &QPushButton::clicked, this, &MainWindow::selectArtifact);
    connect(ui->openArtifactButton, &QPushButton::clicked, this, &MainWindow::openArtifact);
    connect(ui->removeArtifactButton, &QPushButton::clicked, this, &MainWindow::removeArtifact);
    connect(ui->previousButton, &QPushButton::clicked, this, [this] {
        ui->stageList->setCurrentRow(ui->stageList->currentRow() - 1);
    });
    connect(ui->nextButton, &QPushButton::clicked, this, [this] {
        ui->stageList->setCurrentRow(ui->stageList->currentRow() + 1);
    });
    connect(ui->newBatchButton, &QPushButton::clicked, this, [this] {
        if (operation_ == Operation::Idle && !ui->customsPage->busy() && confirmReset())
            resetBatch();
    });

    connect(ui->pickPythonButton, &QPushButton::clicked, this, [this] {
        const QString path = pickFile(tr("选择 Python 程序"), tr("Python 程序 (*.exe);;所有文件 (*)"));
        if (!path.isEmpty())
            ui->pythonPath->setText(QDir::toNativeSeparators(path));
    });
    connect(ui->pickProjectButton, &QPushButton::clicked, this, [this] {
        const QString path = QFileDialog::getExistingDirectory(this, tr("选择刷仓库业务源码目录"), projectDirectory());
        if (!path.isEmpty())
            ui->projectPath->setText(QDir::toNativeSeparators(path));
    });
    connect(ui->projectPath, &QLineEdit::textChanged, this, [this] {
        ui->productIndexPath->setPlaceholderText(QDir::toNativeSeparators(productIndexPath({})));
    });
    connect(ui->pickProductIndexButton, &QPushButton::clicked, this, [this] {
        const QString path = QFileDialog::getOpenFileName(this, tr("选择产品索引表"),
            productIndexPath(ui->productIndexPath->text()), tr("Excel 工作簿 (*.xlsx)"));
        if (!path.isEmpty())
            ui->productIndexPath->setText(QDir::toNativeSeparators(path));
    });
    connect(ui->settingsIndexBookButton, &QPushButton::clicked, this, &MainWindow::openProductIndex);
    connect(ui->saveSettingsButton, &QPushButton::clicked, this, &MainWindow::checkEnvironment);
    connect(ui->configureAccountsButton, &QPushButton::clicked, this, &MainWindow::configureAccounts);

    process_.setProcessChannelMode(QProcess::MergedChannels);
    connect(&process_, &QProcess::readyReadStandardOutput, this, &MainWindow::collectProcessOutput);
    connect(&process_, &QProcess::finished, this, &MainWindow::finishProcess);
    connect(&process_, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart) {
            processOutput_.append(tr("无法启动 Python：%1\n").arg(process_.errorString()).toUtf8());
            finishProcess(1, QProcess::CrashExit);
        }
    });

    ui->stageList->setCurrentRow(0);
    const bool firstStart = !settings.value(QStringLiteral("onboarding/opened"), false).toBool();
    showPage(firstStart ? Page::Guide : Page::Workbench);
    settings.setValue(QStringLiteral("onboarding/opened"), true);
    refreshBatch();
}

MainWindow::~MainWindow()
{
    process_.disconnect(this);
    if (process_.state() != QProcess::NotRunning) {
        process_.kill();
        process_.waitForFinished(1000);
    }
    delete ui;
}

void MainWindow::showPage(Page page)
{
    ui->pages->setCurrentIndex(static_cast<int>(page));
    ui->workbenchNav->setChecked(page == Page::Workbench);
    ui->guideNav->setChecked(page == Page::Guide);
    ui->settingsNav->setChecked(page == Page::Settings);
    ui->newBatchButton->setVisible(page == Page::Workbench);

    switch (page) {
    case Page::Workbench:
        syncCustomsContext();
        ui->pageTitle->setText(tr("批次工作台"));
        ui->pageSubtitle->setText(tr("导入装箱表，按步骤准备货件与交接资料。"));
        break;
    case Page::Guide:
        ui->pageTitle->setText(tr("新手引导"));
        ui->pageSubtitle->setText(tr("先体验本地校验，再处理自己的装箱资料。"));
        break;
    case Page::Settings:
        ui->pageTitle->setText(tr("工作环境"));
        ui->pageSubtitle->setText(tr("配置执行本地脚本所用的 Python 和刷仓库源码路径。"));
        break;
    }
    refreshActions();
}

void MainWindow::showStage(int index)
{
    if (index < 0 || index >= stages.size())
        return;
    const Stage &stage = stages.at(index);
    ui->stepTitle->setText(stage.title);
    ui->stepDescription->setText(stage.description);
    ui->attachmentHint->setText(index == 3 && ui->customsPage->skipsCustoms()
        ? tr("本批已跳过报关，可继续登记领星装箱资料。需要草单的交接请先补齐对应资料。")
        : stage.handoff);
    if (index == 2)
        syncCustomsContext();
    ui->stepPages->setCurrentWidget(index == 2 ? ui->customsPage : ui->stepPages->widget(index == 0 ? 0 : 1));
    refreshArtifacts();
}

void MainWindow::refreshBatch()
{
    const QString path = ui->scanPath->text();
    const QString name = QFileInfo(path).fileName();
    ui->batchName->setText(name.isEmpty() ? tr("当前批次 · 尚未导入装箱表")
                                        : tr("%1 · %2").arg(demoBatch_ ? tr("示例批次") : tr("当前批次"), name));
    QString status;
    switch (validation_) {
    case Validation::Pending: status = path.isEmpty() ? tr("待导入") : tr("待校验"); break;
    case Validation::Running: status = tr("正在校验"); break;
    case Validation::Passed: status = tr("已校验"); break;
    case Validation::Failed: status = tr("校验失败"); break;
    case Validation::Stopped: status = tr("已停止校验"); break;
    }
    ui->batchStatus->setText(ui->transportMode->currentText() + QStringLiteral(" · ") + status);
    ui->batchStatus->setToolTip(validationSummary_);
    ui->stageList->item(0)->setText(stages.at(0).title + QStringLiteral("\n") + status);

    for (int index = 1; index < stages.size(); ++index) {
        if (index == 2) {
            ui->stageList->item(index)->setText(stages.at(index).title + QStringLiteral("\n") + ui->customsPage->stageStatus());
            continue;
        }
        qsizetype count = 0;
        for (const QString &path : attachments_.at(index))
            count += !path.isEmpty();
        const QString progress = count == 0 ? tr("待登记资料")
            : tr("已登记 %1/%2 项").arg(count).arg(stages.at(index).files.size());
        ui->stageList->item(index)->setText(stages.at(index).title + QStringLiteral("\n") + progress);
    }
    refreshActions();
}

void MainWindow::refreshArtifacts()
{
    const int step = ui->stageList->currentRow();
    if (step <= 0 || step == 2) {
        refreshActions();
        return;
    }

    const int oldRow = ui->artifactTable->currentRow();
    const QSignalBlocker block(ui->artifactTable);
    const Stage &stage = stages.at(step);
    ui->artifactTable->clearContents();
    ui->artifactTable->setRowCount(static_cast<int>(stage.files.size()));
    for (int row = 0; row < stage.files.size(); ++row) {
        ui->artifactTable->setItem(row, 0, new QTableWidgetItem(stage.files.at(row).title));
        const QString &path = attachments_.at(step).at(row);
        auto *item = new QTableWidgetItem(path.isEmpty() ? tr("未登记") : QFileInfo(path).fileName());
        item->setToolTip(QDir::toNativeSeparators(path));
        ui->artifactTable->setItem(row, 1, item);
    }
    ui->artifactTable->selectRow(qBound(0, oldRow, static_cast<int>(stage.files.size()) - 1));
    refreshActions();
}

void MainWindow::refreshActions()
{
    const bool idle = operation_ == Operation::Idle && !ui->customsPage->busy();
    ui->customsPage->setAvailable(operation_ == Operation::Idle);
    ui->validateButton->setEnabled(idle);
    ui->stopButton->setEnabled(operation_ == Operation::Validate);
    ui->demoButton->setEnabled(idle);
    ui->pickScanButton->setEnabled(idle);
    ui->transportMode->setEnabled(idle);
    ui->newBatchButton->setEnabled(idle);
    ui->saveSettingsButton->setEnabled(idle);
    ui->configureAccountsButton->setEnabled(idle);
    ui->pythonPath->setEnabled(idle);
    ui->projectPath->setEnabled(idle);
    ui->productIndexPath->setEnabled(idle);
    ui->pickPythonButton->setEnabled(idle);
    ui->pickProjectButton->setEnabled(idle);
    ui->pickProductIndexButton->setEnabled(idle);
    ui->settingsIndexBookButton->setEnabled(idle);

    const int step = ui->stageList->currentRow();
    const int row = ui->artifactTable->currentRow();
    const bool selected = step > 0 && row >= 0 && row < attachments_.at(step).size();
    const bool attached = selected && !attachments_.at(step).at(row).isEmpty();
    ui->runAmazonButton->setVisible(step == 1);
    ui->runAmazonButton->setEnabled(idle);
    ui->selectArtifactButton->setEnabled(selected && idle);
    ui->openArtifactButton->setEnabled(attached);
    ui->removeArtifactButton->setEnabled(attached && idle);
    ui->previousButton->setEnabled(step > 0);
    ui->nextButton->setEnabled(step >= 0 && step + 1 < stages.size());
}

bool MainWindow::confirmReset()
{
    bool hasFiles = !ui->scanPath->text().isEmpty();
    for (const QStringList &paths : attachments_) {
        for (const QString &path : paths)
            hasFiles = hasFiles || !path.isEmpty();
    }
    return !hasFiles || QMessageBox::question(
        this, tr("开始新批次"),
        tr("清空当前窗口中的装箱表和资料登记？登记所引用的原文件会保留。"),
        QMessageBox::Yes | QMessageBox::No, QMessageBox::No) == QMessageBox::Yes;
}

void MainWindow::resetBatch()
{
    for (QStringList &paths : attachments_)
        paths.fill(QString());
    setScanWorkbook({}, false);
    showPage(Page::Workbench);
    ui->stageList->setCurrentRow(0);
}

QString MainWindow::pickFile(const QString &caption, const QString &filter)
{
    QSettings settings;
    const QString initial = settings.value(QStringLiteral("files/lastDirectory"), projectDirectory()).toString();
    const QString path = QFileDialog::getOpenFileName(this, caption, initial, filter);
    if (!path.isEmpty())
        settings.setValue(QStringLiteral("files/lastDirectory"), QFileInfo(path).absolutePath());
    return path;
}

void MainWindow::selectScanWorkbook()
{
    if (operation_ != Operation::Idle || ui->customsPage->busy())
        return;
    const QString path = pickFile(tr("选择扫码装箱表"), tr("Excel 工作簿 (*.xlsx)"));
    if (path.isEmpty())
        return;
    const QString previous = QDir::fromNativeSeparators(ui->scanPath->text());
    if (!previous.isEmpty() && path != previous) {
        if (!confirmReset())
            return;
        resetBatch();
    }
    setScanWorkbook(path, false);
}

void MainWindow::setScanWorkbook(const QString &path, bool demo)
{
    ui->scanPath->setText(QDir::toNativeSeparators(path));
    ui->scanPath->setToolTip(QDir::toNativeSeparators(path));
    demoBatch_ = demo;
    invalidateValidation();
}

void MainWindow::invalidateValidation()
{
    validation_ = Validation::Pending;
    validationSummary_.clear();
    ui->validationLog->clear();
    syncCustomsContext();
    refreshBatch();
}

void MainWindow::syncCustomsContext()
{
    const QString indexSetting = QSettings().value(QStringLiteral("engine/productIndex")).toString();
    ui->customsPage->setContext(pythonProgram(), projectDirectory(), QDir::fromNativeSeparators(ui->scanPath->text()),
                                ui->transportMode->currentData().toString(), QDir::fromNativeSeparators(attachments_.at(1).at(0)),
                                productIndexPath(indexSetting));
}

void MainWindow::runAmazonShipment()
{
    if (operation_ != Operation::Idle || ui->customsPage->busy())
        return;

    const int step = ui->stageList->currentRow();
    if (ui->scanPath->text().isEmpty() || demoBatch_) {
        selectScanWorkbook();
        ui->stageList->setCurrentRow(step);
        if (ui->scanPath->text().isEmpty() || demoBatch_)
            return;
    }
    const QString python = pythonProgram();
    const QString root = projectDirectory();
    if (python.isEmpty() || !QFileInfo(QDir(root).filePath(QStringLiteral("001刷仓库.py"))).isFile()) {
        QMessageBox::warning(this, tr("无法启动 001"), tr("请在工作环境中配置 Python 和刷仓库源码目录。"));
        return;
    }
    const QString scan = QDir::fromNativeSeparators(ui->scanPath->text());
    if (!QFileInfo(scan).isFile()) {
        QMessageBox::warning(this, tr("无法启动 001"), tr("找不到当前装箱表，请重新选择文件。"));
        return;
    }

    QFile shipmentEngine(QDir(root).filePath(QStringLiteral("ziniao_login.py")));
    if (!shipmentEngine.open(QIODevice::ReadOnly) || !shipmentEngine.readAll().contains("--expected-store")) {
        QMessageBox::warning(this, tr("001 需要更新"),
            tr("当前业务目录中的 001 脚本版本较旧。更新 ziniao_login.py 后，工作台才能按界面确认的店铺启动。"));
        return;
    }

    QJsonObject config = WorkbenchConfigDialog::readConfiguration(python, root);
    if (!config.value(QStringLiteral("ziniao_ready")).toBool()) {
        WorkbenchConfigDialog setup(python, root, config, this);
        if (setup.exec() != QDialog::Accepted)
            return;
        config = setup.configuration();
        if (!config.value(QStringLiteral("ziniao_ready")).toBool()) {
            QStringList missing;
            for (const QJsonValue &field : config.value(QStringLiteral("ziniao_missing")).toArray())
                missing.append(field.toString());
            QMessageBox::warning(this, tr("请补齐紫鸟配置"),
                tr("请在「账号与店铺」补齐紫鸟配置。%1").arg(missing.join(QStringLiteral("、"))));
            return;
        }
    }

    bool hasPriorDocuments = false;
    for (int stage = 1; stage < attachments_.size(); ++stage) {
        for (const QString &path : attachments_.at(stage))
            hasPriorDocuments = hasPriorDocuments || !path.isEmpty();
    }
    if (hasPriorDocuments && QMessageBox::question(
            this, tr("使用当前装箱表新建货件"),
            tr("当前批次已有登记资料。新货件成功导出后，工作台将登记新结果并清除上一票的资料登记。原货件及文件会保留。"),
            QMessageBox::Yes | QMessageBox::No, QMessageBox::No) != QMessageBox::Yes)
        return;

    AmazonShipmentDialog dialog(python, root, scan, ui->transportMode->currentData().toString(),
                                config.value(QStringLiteral("effective_store_name")).toString(), this);
    connect(&dialog, &AmazonShipmentDialog::resultReady, this, [this, &dialog](const QString &path) {
        if (!QFileInfo(path).isFile() || path == attachments_.at(1).at(0))
            return;
        for (QStringList &files : attachments_)
            files.fill(QString());
        attachments_[1][0] = path;
        const QString archivedScan = dialog.archivedScanPath();
        if (QFileInfo(archivedScan).isFile())
            setScanWorkbook(archivedScan, false);
        else
            syncCustomsContext();
        refreshArtifacts();
        refreshBatch();
    });
    dialog.exec();
}

void MainWindow::selectArtifact()
{
    if (operation_ != Operation::Idle || ui->customsPage->busy())
        return;
    const int step = ui->stageList->currentRow();
    const int row = ui->artifactTable->currentRow();
    if (step <= 0 || row < 0 || row >= attachments_.at(step).size())
        return;

    const Attachment &attachment = stages.at(step).files.at(row);
    const QString path = pickFile(tr("登记 %1").arg(attachment.title), attachment.filter);
    if (path.isEmpty())
        return;

    attachments_[step][row] = path;
    if (step == 1)
        syncCustomsContext();
    refreshArtifacts();
    refreshBatch();
}

void MainWindow::openArtifact()
{
    const int step = ui->stageList->currentRow();
    const int row = ui->artifactTable->currentRow();
    if (step <= 0 || row < 0 || row >= attachments_.at(step).size())
        return;

    const QString &path = attachments_.at(step).at(row);
    if (!path.isEmpty() && (!QFileInfo::exists(path) || !QDesktopServices::openUrl(QUrl::fromLocalFile(path))))
        QMessageBox::warning(this, tr("无法打开"), tr("请确认文件仍存在，并已安装相应的查看程序。"));
}

void MainWindow::removeArtifact()
{
    const int step = ui->stageList->currentRow();
    const int row = ui->artifactTable->currentRow();
    if (step <= 0 || row < 0 || row >= attachments_.at(step).size())
        return;
    attachments_[step][row].clear();
    if (step == 1)
        syncCustomsContext();
    refreshArtifacts();
    refreshBatch();
}

QString MainWindow::pythonProgram() const
{
    const QString program = QDir::fromNativeSeparators(ui->pythonPath->text().trimmed());
    if (program.isEmpty())
        return defaultPython();
    if (QDir::isAbsolutePath(program))
        return QFileInfo(program).isFile() ? program : QString();
    return QStandardPaths::findExecutable(program);
}

QString MainWindow::projectDirectory() const
{
    return QDir::fromNativeSeparators(ui->projectPath->text().trimmed());
}

QString MainWindow::productIndexPath(const QString &setting) const
{
    const QString path = QDir::fromNativeSeparators(setting.trimmed());
    if (QDir::isAbsolutePath(path))
        return QDir::cleanPath(path);
    const QString root = projectDirectory();
    if (root.isEmpty())
        return {};
    return QDir::cleanPath(QDir(root).absoluteFilePath(path.isEmpty() ? QStringLiteral("索引表.xlsx") : path));
}

void MainWindow::saveEnvironmentSettings()
{
    QSettings settings;
    settings.setValue(QStringLiteral("engine/python"), ui->pythonPath->text().trimmed());
    settings.setValue(QStringLiteral("engine/root"), ui->projectPath->text().trimmed());
    settings.setValue(QStringLiteral("engine/productIndex"), ui->productIndexPath->text().trimmed());
    syncCustomsContext();
}

void MainWindow::openProductIndex()
{
    const QString index = productIndexPath(ui->productIndexPath->text());
    ProductIndexDialog dialog(pythonProgram(), projectDirectory(), index, this);
    connect(&dialog, &ProductIndexDialog::indexUpdated, this, [this, index] {
        ui->customsPage->invalidateIndex(index);
    });
    dialog.exec();
}

void MainWindow::validate(bool demo)
{
    if (operation_ != Operation::Idle)
        return;
    const QString root = projectDirectory();
    const QString script = QDir(root).filePath(QStringLiteral("001刷仓库.py"));
    if (pythonProgram().isEmpty() || root.isEmpty() || !QFileInfo(script).isFile()) {
        showPage(Page::Settings);
        ui->environmentLog->setPlainText(tr("请选中有效的 Python 程序，以及包含 001刷仓库.py 的目录。"));
        return;
    }

    if (demo) {
        if (!demoDirectory_.isValid()) {
            QMessageBox::warning(this, tr("示例目录不可用"), tr("无法创建临时目录，请检查本机临时目录权限。"));
            return;
        }
        if (!demoBatch_) {
            if (!confirmReset())
                return;
            resetBatch();
        }
        setScanWorkbook(demoDirectory_.filePath(QStringLiteral("示例装箱表.xlsx")), true);
    } else if (ui->scanPath->text().isEmpty()) {
        selectScanWorkbook();
        if (ui->scanPath->text().isEmpty())
            return;
    }

    const QString workbook = QDir::fromNativeSeparators(ui->scanPath->text());
    if (!demo && !QFileInfo(workbook).isFile()) {
        validation_ = Validation::Failed;
        ui->validationLog->setPlainText(tr("装箱表已移走，请重新选择文件。"));
        refreshBatch();
        return;
    }

    const QStringList checkArguments = {
        QStringLiteral("--workbook"), workbook,
        QStringLiteral("--mode"), ui->transportMode->currentData().toString(),
        QStringLiteral("--validate-only")
    };
    QStringList arguments;
    if (demo) {
        // 这里仅生成临时训练数据，再将相同的校验参数交给现有入口。
        const QString createAndValidate = QStringLiteral(
            "import runpy, sys\n"
            "from openpyxl import Workbook\n"
            "script, args = sys.argv[1], sys.argv[2:]\n"
            "book = Workbook()\n"
            "book.active.append(['SKU', 'FNSKU', '总数量', '装箱数量', '箱子编号'])\n"
            "book.active.append(['DEMO-SKU', 'X000DEMO01', 2, 2, 'BX01'])\n"
            "book.save(args[1])\n"
            "sys.argv = [script, *args]\n"
            "runpy.run_path(script, run_name='__main__')\n");
        arguments = {QStringLiteral("-c"), createAndValidate, script};
    } else {
        arguments = {script};
    }
    arguments.append(checkArguments);

    showPage(Page::Workbench);
    ui->stageList->setCurrentRow(0);
    validation_ = Validation::Running;
    validationSummary_.clear();
    ui->validationLog->setPlainText(tr("正在运行本地装箱校验…"));
    startProcess(Operation::Validate, arguments);
    refreshBatch();
}

void MainWindow::configureAccounts()
{
    if (operation_ != Operation::Idle || ui->customsPage->busy())
        return;
    const QString python = pythonProgram();
    const QString root = projectDirectory();
    WorkbenchConfigDialog dialog(python, root, WorkbenchConfigDialog::readConfiguration(python, root), this);
    if (dialog.exec() == QDialog::Accepted) {
        saveEnvironmentSettings();
        ui->environmentLog->setPlainText(tr("配置已保存到 %1。")
            .arg(QDir::toNativeSeparators(dialog.configuration().value(QStringLiteral("config_path")).toString())));
    }
}

void MainWindow::checkEnvironment()
{
    if (operation_ != Operation::Idle)
        return;

    const QString root = projectDirectory();
    if (pythonProgram().isEmpty() || root.isEmpty()
        || !QFileInfo(QDir(root).filePath(QStringLiteral("001刷仓库.py"))).isFile()) {
        ui->environmentLog->setPlainText(tr("请检查 Python 程序路径以及业务目录内的 001刷仓库.py。"));
        return;
    }

    saveEnvironmentSettings();
    ui->environmentLog->setPlainText(tr("正在检查本地依赖…"));
    startProcess(Operation::CheckEnvironment, {
        QStringLiteral("-c"),
        QStringLiteral("import sys, platform, importlib.util, requests, openpyxl, xlrd, xlwt, xlutils; "
                       "print(sys.executable); print('Python', platform.python_version()); "
                       "print('requests', requests.__version__); print('openpyxl', openpyxl.__version__); "
                       "print('xlrd / xlwt / xlutils: OK'); "
                       "print('pypdf: OK' if importlib.util.find_spec('pypdf') else '缺少 pypdf，使用箱标 PDF 分箱时需要安装')")
    });
}

void MainWindow::startProcess(Operation operation, const QStringList &arguments)
{
    operation_ = operation;
    stopRequested_ = false;
    processOutput_.clear();
    QProcessEnvironment environment = QProcessEnvironment::systemEnvironment();
    environment.insert(QStringLiteral("PYTHONIOENCODING"), QStringLiteral("utf-8"));
    process_.setProcessEnvironment(environment);
    process_.setWorkingDirectory(projectDirectory());
    process_.start(pythonProgram(), pythonCommand(arguments));
    refreshActions();
}

void MainWindow::collectProcessOutput()
{
    processOutput_.append(process_.readAllStandardOutput());
    // 保留原始字节直到解码，避免跨块的 UTF-8 字符永久损坏。
    setLogText(operation_ == Operation::Validate ? ui->validationLog : ui->environmentLog,
               QString::fromUtf8(processOutput_));
}

void MainWindow::finishProcess(int exitCode, QProcess::ExitStatus exitStatus)
{
    if (operation_ == Operation::Idle)
        return;
    collectProcessOutput();
    const bool passed = exitStatus == QProcess::NormalExit && exitCode == 0;

    if (operation_ == Operation::Validate) {
        if (stopRequested_) {
            validation_ = Validation::Stopped;
            ui->validationLog->appendPlainText(tr("已停止本地校验。"));
        } else if (passed) {
            validation_ = Validation::Passed;
            const QRegularExpression summary(QStringLiteral("已选择[海空]运[：:]\\s*([^\\r\\n]+)"));
            validationSummary_ = summary.match(QString::fromUtf8(processOutput_)).captured(1);
            ui->validationLog->appendPlainText(tr("装箱校验通过。可以查看后续步骤的资料要求。"));
        } else {
            validation_ = Validation::Failed;
            ui->validationLog->appendPlainText(tr("校验未通过，请按日志提示检查文件或工作环境。"));
        }
    } else {
        ui->environmentLog->appendPlainText(passed
            ? tr("工作环境已保存。装箱校验和报关工作簿依赖检查通过。")
            : tr("工作环境已保存。依赖检查未通过，请核对上方错误。"));
        const QString index = productIndexPath(ui->productIndexPath->text());
        const QFileInfo indexFile(index);
        ui->environmentLog->appendPlainText((indexFile.isFile() && indexFile.suffix().compare(QStringLiteral("xlsx"), Qt::CaseInsensitive) == 0
            ? tr("已找到产品索引表 %1。可打开「查看 / 更新索引」核对内容。")
            : tr("当前路径没有可用的 Excel 索引表 %1。可浏览选表或从领星创建索引。"))
            .arg(QDir::toNativeSeparators(index)));
    }
    operation_ = Operation::Idle;
    refreshBatch();
}

void MainWindow::stopValidation()
{
    if (operation_ == Operation::Validate && process_.state() != QProcess::NotRunning) {
        stopRequested_ = true;
        process_.kill();
    }
}
